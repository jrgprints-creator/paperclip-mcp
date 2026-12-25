"""Issue attachments: upload a file to an issue (from base64 or an https link), copy one from
another issue, and list them.

Paperclip takes attachments only as a multipart file upload
(POST /api/companies/{companyId}/issues/{issueId}/attachments, field "file"), which the
JSON-only tools and `api_request` can't send. `attach_file` does that upload for you.

Safety rules for the link source (the server fetches the file itself, so the link must not be
usable to reach anything private):
    - https only, port 443, no user:password@ in the link;
    - the host must resolve only to public internet addresses (no loopback, private, link-local,
      CGNAT/Tailscale 100.64.0.0/10, multicast or reserved ranges), checked on every redirect;
    - the connection is pinned to the address that passed the check (no DNS rebinding);
    - at most 5 redirects, a size cap enforced while downloading, and a 60 second timeout.

Configuration (environment variables):
    PAPERCLIP_MCP_ATTACHMENT_MAX_BYTES  Largest file the tool accepts. Default 10 MiB, the
                                        same as Paperclip's own default upload limit
                                        (PAPERCLIP_ATTACHMENT_MAX_BYTES). Capped at 100 MiB.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import ipaddress
import mimetypes
import os
import re
import socket
import unicodedata
from email.message import Message
from email.utils import collapse_rfc2231_value
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx

from paperclip_mcp import core
from paperclip_mcp.core import COMPANY, PaperclipError, fail, get, mcp

# ── Limits and allowlist ──────────────────────────────────────────────────────

_DEFAULT_MAX_BYTES = 10 * 1024 * 1024
_HARD_MAX_BYTES = 100 * 1024 * 1024
_FETCH_TIMEOUT = 60  # seconds
_MAX_REDIRECTS = 5


def max_attachment_bytes() -> int:
    raw = os.environ.get("PAPERCLIP_MCP_ATTACHMENT_MAX_BYTES", "").strip()
    try:
        value = int(raw) if raw else _DEFAULT_MAX_BYTES
    except ValueError:
        value = _DEFAULT_MAX_BYTES
    return max(1, min(value, _HARD_MAX_BYTES))


# Images, video, audio, PDF, spreadsheets, documents and plain text. Deliberately left out:
# HTML and SVG (can carry scripts), archives and executables.
ALLOWED_CONTENT_TYPES: frozenset[str] = frozenset(
    {
        # images
        "image/png",
        "image/jpeg",
        "image/webp",
        "image/gif",
        "image/heic",
        "image/heif",
        # video
        "video/mp4",
        "video/webm",
        "video/quicktime",
        "video/x-m4v",
        # audio
        "audio/mpeg",
        "audio/mp4",
        "audio/ogg",
        "audio/wav",
        "audio/webm",
        # documents
        "application/pdf",
        "application/msword",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.oasis.opendocument.text",
        "application/vnd.ms-powerpoint",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "application/vnd.oasis.opendocument.presentation",
        # spreadsheets
        "text/csv",
        "application/vnd.ms-excel",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.oasis.opendocument.spreadsheet",
        # text
        "text/plain",
        "text/markdown",
        "application/json",
    }
)

_TYPE_ALIASES = {
    "image/jpg": "image/jpeg",
    "audio/x-wav": "audio/wav",
    "audio/wave": "audio/wav",
    "audio/mp3": "audio/mpeg",
    "audio/x-m4a": "audio/mp4",
    "text/x-markdown": "text/markdown",
    "application/csv": "text/csv",
}

_EXTRA_EXTENSIONS = {
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".m4v": "video/x-m4v",
    ".m4a": "audio/mp4",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".webp": "image/webp",
    ".webm": "video/webm",
    ".csv": "text/csv",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".ods": "application/vnd.oasis.opendocument.spreadsheet",
    ".odt": "application/vnd.oasis.opendocument.text",
    ".odp": "application/vnd.oasis.opendocument.presentation",
}

_GENERIC_TYPES = {"", "application/octet-stream", "binary/octet-stream", "application/x-binary"}


def normalize_content_type(value: str) -> str:
    base = value.split(";", 1)[0].strip().lower()
    return _TYPE_ALIASES.get(base, base)


def guess_content_type(filename: str) -> str:
    ext = os.path.splitext(filename)[1].lower()
    if ext in _EXTRA_EXTENSIONS:
        return _EXTRA_EXTENSIONS[ext]
    guessed, _ = mimetypes.guess_type(filename, strict=False)
    return normalize_content_type(guessed or "")


def check_content_type(content_type: str) -> str:
    if content_type not in ALLOWED_CONTENT_TYPES:
        raise fail(
            f"Content type '{content_type or '(unknown)'}' is not allowed. Allowed: images, "
            "video, audio, PDF, spreadsheets, documents and plain text "
            f"({', '.join(sorted(ALLOWED_CONTENT_TYPES))})."
        )
    return content_type


def clean_filename(name: str) -> str:
    """Keep only the last path segment, drop control characters, cap the length."""
    base = re.split(r"[\\/]", name.strip())[-1]
    base = "".join(ch for ch in base if unicodedata.category(ch)[0] != "C").strip()
    if base in ("", ".", ".."):
        raise fail("filename must be a plain file name such as 'hero-v3.mp4'.")
    if len(base) > 200:
        stem, ext = os.path.splitext(base)
        base = stem[: 200 - len(ext)] + ext
    return base


def _human(size: int) -> str:
    return f"{size / (1024 * 1024):.1f} MB" if size >= 1024 * 1024 else f"{size} bytes"


# ── base64 source ─────────────────────────────────────────────────────────────


def decode_base64(content_base64: str, limit: int) -> bytes:
    text = content_base64.strip()
    if text.startswith("data:") and "," in text:
        text = text.split(",", 1)[1]  # accept a data: URL
    text = re.sub(r"\s+", "", text)
    if (len(text) * 3) // 4 > limit + 3:
        raise fail(f"File is larger than the {_human(limit)} limit.")
    try:
        data = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise fail(f"content_base64 is not valid base64 ({exc}).") from exc
    if len(data) > limit:
        raise fail(f"File is larger than the {_human(limit)} limit.")
    return data


# ── URL source ────────────────────────────────────────────────────────────────

_BLOCKED_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".lan",
    ".home",
    ".home.arpa",
    ".ts.net",
    ".tailscale.net",
    ".corp",
    ".intranet",
)

_DRIVE_FILE_RE = re.compile(r"^/file/d/([A-Za-z0-9_-]{10,})")


def rewrite_share_link(url: str) -> str:
    """Turn a Google Drive "view" share link into its direct-download address."""
    parts = urlsplit(url)
    if (parts.hostname or "").lower() != "drive.google.com":
        return url
    match = _DRIVE_FILE_RE.match(parts.path)
    file_id = match.group(1) if match else None
    if not file_id and parts.path in ("/open", "/uc"):
        ids = parse_qs(parts.query).get("id") or []
        file_id = ids[0] if ids and re.fullmatch(r"[A-Za-z0-9_-]{10,}", ids[0]) else None
    if not file_id:
        return url
    return f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"


def is_public_address(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_global) and not ip.is_multicast


async def resolve_host(host: str) -> list[str]:
    """Resolve a host name to its addresses (module-level so tests can replace it)."""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return sorted({str(info[4][0]) for info in infos})


async def check_url(url: str) -> tuple[str, str]:
    """Validate a link. Returns (host, address to connect to). Raises on anything unsafe."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise fail(f"Not a valid link: {url!r} ({exc}).") from exc
    if parts.scheme.lower() != "https":
        raise fail("Only https:// links are allowed.")
    if parts.username is not None or parts.password is not None:
        raise fail("Links with a user name or password in them are not allowed.")
    if port not in (None, 443):
        raise fail("Only links on the standard https port (443) are allowed.")
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        raise fail("The link has no host name.")

    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if not is_public_address(host):
            raise fail("Links to private or local network addresses are not allowed.")
        return host, host

    if "." not in host or host == "localhost" or host.endswith(_BLOCKED_HOST_SUFFIXES):
        raise fail(f"Links to private or local host names ('{host}') are not allowed.")
    try:
        addresses = await resolve_host(host)
    except OSError as exc:
        raise fail(f"Could not look up '{host}' ({exc}).") from exc
    if not addresses:
        raise fail(f"'{host}' did not resolve to any address.")
    if not all(is_public_address(a) for a in addresses):
        raise fail(f"'{host}' points to a private or local network address; not allowed.")
    return host, addresses[0]


def _pinned_url(url: str, address: str) -> str:
    parts = urlsplit(url)
    ip_host = f"[{address}]" if ":" in address else address
    target = parts.path or "/"
    if parts.query:
        target += f"?{parts.query}"
    return f"https://{ip_host}{target}"


async def fetch_url(url: str, limit: int) -> tuple[bytes, str, str]:
    """Download a public https link. Returns (content, response content type, final URL)."""
    current = rewrite_share_link(url.strip())
    async with httpx.AsyncClient(
        timeout=_FETCH_TIMEOUT,
        transport=core._transport,
        follow_redirects=False,
        trust_env=False,  # never route through a proxy that could bypass the address checks
    ) as client:
        for _ in range(_MAX_REDIRECTS + 1):
            host, address = await check_url(current)
            request = client.build_request(
                "GET",
                _pinned_url(current, address),
                headers={"Host": host, "Accept": "*/*", "User-Agent": "paperclip-mcp"},
                extensions={"sni_hostname": host},
            )
            try:
                response = await client.send(request, stream=True)
            except httpx.RequestError as exc:
                raise fail(f"Could not download {host}: {exc}") from exc
            try:
                if response.is_redirect:
                    location = response.headers.get("location", "")
                    if not location:
                        raise fail(f"{host} sent a redirect with no destination.")
                    current = urljoin(current, location)
                    continue
                if not response.is_success:
                    raise fail(f"Download from {host} failed with HTTP {response.status_code}.")
                declared = response.headers.get("content-length", "")
                if declared.isdigit() and int(declared) > limit:
                    raise fail(f"File is larger than the {_human(limit)} limit.")
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > limit:
                        raise fail(f"File is larger than the {_human(limit)} limit.")
                    chunks.append(chunk)
                return (
                    b"".join(chunks),
                    normalize_content_type(response.headers.get("content-type", "")),
                    current,
                )
            finally:
                await response.aclose()
    raise fail(f"Too many redirects (more than {_MAX_REDIRECTS}).")


# ── Paperclip source (copy_attachment) ────────────────────────────────────────

_ISSUE_IDENTIFIER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]*-[0-9]+$")


def filename_from_disposition(header: str) -> str:
    """File name from a Content-Disposition header; the encoded filename* form wins."""
    message = Message()
    message["Content-Disposition"] = header
    params = message.get_params(failobj=[], header="content-disposition")
    names = [value for key, value in params if key.lower() == "filename"]
    encoded = [value for value in names if isinstance(value, tuple)]
    chosen = (encoded or names or [""])[0]
    return collapse_rfc2231_value(chosen)


async def download_attachment(attachment_id: str, limit: int) -> tuple[bytes, str, str]:
    """Read a stored attachment from Paperclip. Returns (content, file name, content type)."""
    path = f"/attachments/{attachment_id}/content"
    headers = core.build_headers("GET", has_body=False) | {"Accept": "*/*"}
    too_large = f"Attachment {attachment_id} is larger than the {_human(limit)} limit."
    try:
        async with (
            httpx.AsyncClient(
                timeout=_FETCH_TIMEOUT, transport=core._transport, follow_redirects=False
            ) as client,
            client.stream("GET", f"{core.API_URL}{path}", headers=headers) as response,
        ):
            if not response.is_success:
                await response.aread()
                core._result_or_raise("GET", path, response)
            declared = response.headers.get("content-length", "")
            if declared.isdigit() and int(declared) > limit:
                raise fail(too_large)
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data += chunk
                if len(data) > limit:
                    raise fail(too_large)
            response.headers.encoding = "iso-8859-1"  # Paperclip sends é etc. as Latin-1
            return (
                bytes(data),
                filename_from_disposition(response.headers.get("content-disposition", "")),
                normalize_content_type(response.headers.get("content-type", "")),
            )
    except httpx.RequestError as exc:
        raise PaperclipError(
            "GET", path, None, f"Could not download the attachment from Paperclip ({exc})"
        ) from exc


# ── Tools ─────────────────────────────────────────────────────────────────────


async def _resolve_issue(issue_id: str) -> dict[str, Any]:
    issue = await get(f"/issues/{issue_id.strip()}")
    if not isinstance(issue, dict) or not issue.get("id"):
        raise fail(f"Could not find issue '{issue_id}'.")
    if issue.get("companyId") and issue["companyId"] != COMPANY:
        raise fail(
            f"Issue '{issue_id}' belongs to another company; this connector only attaches "
            "files to its own company's issues."
        )
    return issue


@mcp.tool(tags={"issues"})
async def attach_file(
    issue_id: str,
    filename: str,
    content_type: str = "",
    content_base64: str = "",
    url: str = "",
    issue_comment_id: str = "",
) -> Any:
    """Attach a file to an issue: a screenshot, video, PDF, spreadsheet or text file.

    Give the file in exactly ONE of two ways:
      - url: a public https link the server downloads itself, e.g. a Google Drive file shared
        as "anyone with the link" (share links are converted to the download address), a
        Dropbox "?dl=1" link or a signed storage URL. Private, local and Tailscale addresses
        are refused, and the link may redirect at most 5 times.
      - content_base64: the file's bytes, base64-encoded (a data: URL also works). Best for
        small files; large files are far easier to pass as a link.

    The file must be at most PAPERCLIP_MCP_ATTACHMENT_MAX_BYTES (default 10 MB, which is also
    Paperclip's own default limit). Allowed types: images (png, jpeg, webp, gif, heic),
    video (mp4, webm, mov, m4v), audio (mp3, m4a, ogg, wav, webm), PDF, Word/PowerPoint/
    OpenDocument files, spreadsheets (csv, xls, xlsx, ods) and plain text, markdown or JSON.

    Args:
        issue_id: Issue UUID or identifier (e.g. "LIS-1568"). Must be in this company.
        filename: Name to show in Paperclip, e.g. "hero-9x16-v3.mp4".
        content_type: MIME type such as "video/mp4". Empty: taken from the download's
                      Content-Type, else guessed from the filename.
        content_base64: The file as base64. Leave empty when using url.
        url: A public https link to the file. Leave empty when using content_base64.
        issue_comment_id: Optional comment UUID to attach the file to that comment.

    Returns the new attachment (its `id`, `contentType`, `byteSize`, `sha256`,
    `contentPath`) plus `issueIdentifier`.
    """
    has_b64, has_url = bool(content_base64.strip()), bool(url.strip())
    if has_b64 == has_url:
        raise fail("Give exactly one of content_base64 or url.")
    name = clean_filename(filename)
    if issue_comment_id and not core.is_uuid(issue_comment_id):
        raise fail("issue_comment_id must be a comment UUID.")
    declared = normalize_content_type(content_type)
    if declared:
        check_content_type(declared)

    issue = await _resolve_issue(issue_id)
    limit = max_attachment_bytes()

    if has_b64:
        data = decode_base64(content_base64, limit)
        detected = ""
    else:
        data, detected, _final = await fetch_url(url, limit)
        if detected == "text/html" and declared != "text/html":
            raise fail(
                "The link returned a web page, not the file. If it's a Google Drive file, "
                "check it's shared as 'anyone with the link'; otherwise use a direct "
                "download link."
            )

    if not data:
        raise fail("The file is empty.")

    final_type = declared
    if not final_type:
        final_type = detected if detected not in _GENERIC_TYPES else ""
        if final_type not in ALLOWED_CONTENT_TYPES:
            final_type = guess_content_type(name) or final_type
    check_content_type(final_type)

    fields = {"issueCommentId": issue_comment_id} if issue_comment_id else None
    result = await core.upload(
        f"/companies/{COMPANY}/issues/{issue['id']}/attachments",
        filename=name,
        content=data,
        content_type=final_type,
        fields=fields,
    )
    if isinstance(result, dict):
        result.setdefault("issueIdentifier", issue.get("identifier"))
        result.setdefault("source", "url" if has_url else "base64")
    return result


@mcp.tool(tags={"issues"})
async def copy_attachment(attachment_id: str, target_issue_id: str, comment_id: str = "") -> Any:
    """Copy a file already attached to one issue onto another issue, also across companies.

    The connector moves the bytes itself inside Paperclip; they are never returned. The
    original stays where it is. The file name is kept, and a generic stored type
    (application/octet-stream) is replaced by the one the file name suggests. The copy is
    read back and its SHA-256 compared with the original. Each call adds a new attachment,
    so check list_attachments on the target first to avoid duplicates.

    The file must be at most PAPERCLIP_MCP_ATTACHMENT_MAX_BYTES (default 10 MB, which is also
    Paperclip's own default limit).

    Args:
        attachment_id: UUID of the attachment to copy (see list_attachments).
        target_issue_id: Issue UUID or identifier (e.g. "LIS-1296") to copy it to. May be in
                         any company the configured key can access.
        comment_id: Optional comment UUID on the target issue to attach the copy to.

    Returns the new attachment's `id`, `filename`, `contentType`, `byteSize` and `sha256`,
    plus `issueIdentifier` and `sourceAttachmentId`.
    """
    source_id, target, comment = attachment_id.strip(), target_issue_id.strip(), comment_id.strip()
    if not core.is_uuid(source_id):
        raise fail("attachment_id must be an attachment UUID.")
    if not (core.is_uuid(target) or _ISSUE_IDENTIFIER_RE.match(target)):
        raise fail("target_issue_id must be an issue UUID or an identifier such as 'LIS-1296'.")
    if comment and not core.is_uuid(comment):
        raise fail("comment_id must be a comment UUID.")

    issue = await get(f"/issues/{target}")
    if not isinstance(issue, dict) or not issue.get("id") or not issue.get("companyId"):
        raise fail(f"Could not find issue '{target}'.")

    limit = max_attachment_bytes()
    data, stored_name, stored_type = await download_attachment(source_id, limit)
    if not data:
        raise fail("The file is empty.")
    name = clean_filename(stored_name or "attachment")
    content_type = stored_type
    if stored_type in _GENERIC_TYPES:
        guessed = guess_content_type(name)
        # HTML, SVG and the like stay generic, so a copy never turns them into active content
        content_type = guessed if guessed in ALLOWED_CONTENT_TYPES else "application/octet-stream"

    result = await core.upload(
        f"/companies/{issue['companyId']}/issues/{issue['id']}/attachments",
        filename=name,
        content=data,
        content_type=content_type,
        fields={"issueCommentId": comment} if comment else None,
    )
    new_id = str(result.get("id") or "") if isinstance(result, dict) else ""
    if not core.is_uuid(new_id):
        raise fail("Paperclip accepted the upload but returned no attachment id; check the issue.")

    label = issue.get("identifier") or target
    try:
        copied, _, _ = await download_attachment(new_id, limit)
    except PaperclipError as exc:
        raise fail(
            f"The file was uploaded to {label} as attachment {new_id}, but the copy could not be "
            f"verified. Do not copy it again before checking. ({exc})"
        ) from exc
    digest = hashlib.sha256(data).hexdigest()
    if hashlib.sha256(copied).hexdigest() != digest:
        raise fail(
            f"SHA-256 mismatch: attachment {new_id} on {label} differs from the original "
            f"{source_id}. The bad copy is still there; remove it in Paperclip."
        )
    return {
        "id": new_id,
        "filename": result.get("originalFilename") or name,
        "contentType": result.get("contentType") or content_type,
        "byteSize": len(copied),
        "sha256": digest,
        "issueIdentifier": issue.get("identifier"),
        "sourceAttachmentId": source_id,
    }


@mcp.tool(tags={"issues"})
async def list_attachments(issue_id: str) -> Any:
    """List an issue's attachments: id, file name, content type, size and contentPath.

    Args:
        issue_id: Issue UUID or identifier (e.g. "LIS-1568").
    """
    return await get(f"/issues/{issue_id.strip()}/attachments")
