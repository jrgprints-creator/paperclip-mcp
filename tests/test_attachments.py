"""Contract tests for attach_file / list_attachments (multipart upload + safe link fetching)."""

from __future__ import annotations

import base64

import httpx
import pytest

from paperclip_mcp.tools import attachments
from tests.conftest import COMPANY, Recorder, call, call_error

ISSUE_UUID = "44444444-4444-4444-4444-444444444444"
PUBLIC_IP = "93.184.216.34"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def issue_responder(company: str = COMPANY):
    def responder(r: httpx.Request) -> httpx.Response | None:
        if r.method == "GET" and r.url.path in (
            "/api/issues/LIS-1568",
            f"/api/issues/{ISSUE_UUID}",
        ):
            return httpx.Response(
                200, json={"id": ISSUE_UUID, "companyId": company, "identifier": "LIS-1568"}
            )
        if r.method == "POST" and r.url.path.endswith("/attachments"):
            return httpx.Response(
                201,
                json={
                    "id": "att-1",
                    "contentType": "image/png",
                    "byteSize": 40,
                    "contentPath": "/api/attachments/att-1/content",
                },
            )
        return None

    return responder


@pytest.fixture
def public_dns(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    table: dict[str, list[str]] = {}

    async def fake_resolve(host: str) -> list[str]:
        return table.get(host, [PUBLIC_IP])

    monkeypatch.setattr(attachments, "resolve_host", fake_resolve)
    return table


def upload_request(recorder: Recorder) -> httpx.Request:
    posts = [r for r in recorder.requests if r.method == "POST"]
    assert len(posts) == 1, "expected exactly one upload"
    return posts[0]


def multipart_text(req: httpx.Request) -> bytes:
    return req.content


# ── base64 ─────────────────────────────────────────────────────────────────────


async def test_attach_base64_uploads_multipart(client, recorder: Recorder) -> None:
    recorder.respond(issue_responder())
    result = await call(
        client,
        "attach_file",
        issue_id="LIS-1568",
        filename="shot.png",
        content_base64=base64.b64encode(PNG).decode(),
    )
    assert result["id"] == "att-1"
    assert result["issueIdentifier"] == "LIS-1568"
    assert result["source"] == "base64"

    req = upload_request(recorder)
    # resolved to the UUID, scoped to the configured company
    assert req.url.path == f"/api/companies/{COMPANY}/issues/{ISSUE_UUID}/attachments"
    assert req.headers["Authorization"] == "Bearer pcp_board_testkey"
    assert req.headers["Content-Type"].startswith("multipart/form-data; boundary=")
    body = multipart_text(req)
    assert b'name="file"; filename="shot.png"' in body
    assert b"Content-Type: image/png" in body
    assert PNG in body


async def test_attach_accepts_data_url_and_comment_id(client, recorder: Recorder) -> None:
    recorder.respond(issue_responder())
    comment = "55555555-5555-5555-5555-555555555555"
    await call(
        client,
        "attach_file",
        issue_id="LIS-1568",
        filename="notes.txt",
        content_type="text/plain; charset=utf-8",
        content_base64="data:text/plain;base64," + base64.b64encode(b"hello").decode(),
        issue_comment_id=comment,
    )
    body = multipart_text(upload_request(recorder))
    assert b'name="issueCommentId"' in body and comment.encode() in body
    assert b"Content-Type: text/plain" in body and b"hello" in body


async def test_filename_is_reduced_to_basename(client, recorder: Recorder) -> None:
    recorder.respond(issue_responder())
    await call(
        client,
        "attach_file",
        issue_id="LIS-1568",
        filename="../../etc/shot\x00.png",
        content_base64=base64.b64encode(PNG).decode(),
    )
    assert b'filename="shot.png"' in multipart_text(upload_request(recorder))


async def test_needs_exactly_one_source(client) -> None:
    text = await call_error(client, "attach_file", issue_id="LIS-1", filename="a.png")
    assert "exactly one" in text
    text = await call_error(
        client,
        "attach_file",
        issue_id="LIS-1",
        filename="a.png",
        content_base64="aGk=",
        url="https://example.com/a.png",
    )
    assert "exactly one" in text


@pytest.mark.parametrize(
    ("filename", "content_type"),
    [("page.html", "text/html"), ("logo.svg", "image/svg+xml"), ("tool.exe", "")],
)
async def test_disallowed_types(client, recorder: Recorder, filename, content_type) -> None:
    recorder.respond(issue_responder())
    text = await call_error(
        client,
        "attach_file",
        issue_id="LIS-1568",
        filename=filename,
        content_type=content_type,
        content_base64="aGk=",
    )
    assert "is not allowed" in text
    assert not [r for r in recorder.requests if r.method == "POST"]


async def test_type_guessed_from_filename(client, recorder: Recorder) -> None:
    recorder.respond(issue_responder())
    await call(
        client,
        "attach_file",
        issue_id="LIS-1568",
        filename="pnl.xlsx",
        content_base64=base64.b64encode(b"PK\x03\x04data").decode(),
    )
    body = multipart_text(upload_request(recorder))
    assert (
        b"Content-Type: application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" in body
    )


async def test_base64_size_cap(client, recorder: Recorder, monkeypatch) -> None:
    monkeypatch.setenv("PAPERCLIP_MCP_ATTACHMENT_MAX_BYTES", "10")
    recorder.respond(issue_responder())
    text = await call_error(
        client,
        "attach_file",
        issue_id="LIS-1568",
        filename="shot.png",
        content_base64=base64.b64encode(PNG).decode(),
    )
    assert "larger than" in text


def test_size_cap_has_hard_ceiling(monkeypatch) -> None:
    monkeypatch.setenv("PAPERCLIP_MCP_ATTACHMENT_MAX_BYTES", str(10**12))
    assert attachments.max_attachment_bytes() == 100 * 1024 * 1024
    monkeypatch.setenv("PAPERCLIP_MCP_ATTACHMENT_MAX_BYTES", "nonsense")
    assert attachments.max_attachment_bytes() == 10 * 1024 * 1024


async def test_invalid_base64(client, recorder: Recorder) -> None:
    recorder.respond(issue_responder())
    text = await call_error(
        client, "attach_file", issue_id="LIS-1568", filename="a.png", content_base64="not*base64"
    )
    assert "not valid base64" in text


async def test_refuses_issue_from_other_company(client, recorder: Recorder) -> None:
    recorder.respond(issue_responder(company="99999999-9999-9999-9999-999999999999"))
    text = await call_error(
        client, "attach_file", issue_id="LIS-1568", filename="a.png", content_base64="aGk="
    )
    assert "another company" in text
    assert not [r for r in recorder.requests if r.method == "POST"]


async def test_server_error_is_surfaced(client, recorder: Recorder) -> None:
    def responder(r: httpx.Request) -> httpx.Response | None:
        if r.method == "POST":
            return httpx.Response(422, json={"error": "Attachment is larger than the 10 MB limit"})
        return issue_responder()(r)

    recorder.respond(responder)
    text = await call_error(
        client,
        "attach_file",
        issue_id="LIS-1568",
        filename="shot.png",
        content_base64=base64.b64encode(PNG).decode(),
    )
    assert "HTTP 422" in text and "10 MB limit" in text


# ── url ────────────────────────────────────────────────────────────────────────


async def test_attach_from_url_pins_resolved_address(
    client, recorder: Recorder, public_dns
) -> None:
    def responder(r: httpx.Request) -> httpx.Response | None:
        if r.url.host == PUBLIC_IP:
            return httpx.Response(200, headers={"content-type": "video/mp4"}, content=b"MP4DATA")
        return issue_responder()(r)

    recorder.respond(responder)
    result = await call(
        client,
        "attach_file",
        issue_id="LIS-1568",
        filename="hero.mp4",
        url="https://cdn.example.com/files/hero.mp4?sig=abc",
    )
    assert result["source"] == "url"
    fetch = next(r for r in recorder.requests if r.url.host == PUBLIC_IP)
    assert fetch.url.scheme == "https"
    assert fetch.url.path == "/files/hero.mp4" and fetch.url.query == b"sig=abc"
    assert fetch.headers["Host"] == "cdn.example.com"
    assert fetch.extensions["sni_hostname"] == "cdn.example.com"
    assert "Authorization" not in fetch.headers  # the Paperclip key never leaves for the link
    body = multipart_text(upload_request(recorder))
    assert b"Content-Type: video/mp4" in body and b"MP4DATA" in body


async def test_drive_share_link_is_rewritten(client, recorder: Recorder, public_dns) -> None:
    def responder(r: httpx.Request) -> httpx.Response | None:
        if r.url.host == PUBLIC_IP:
            return httpx.Response(
                200, headers={"content-type": "application/octet-stream"}, content=b"MP4"
            )
        return issue_responder()(r)

    recorder.respond(responder)
    await call(
        client,
        "attach_file",
        issue_id="LIS-1568",
        filename="hero.mp4",
        url="https://drive.google.com/file/d/1AbCdEfGhIjKlMnOp/view?usp=sharing",
    )
    fetch = next(r for r in recorder.requests if r.url.host == PUBLIC_IP)
    assert fetch.headers["Host"] == "drive.usercontent.google.com"
    assert dict(fetch.url.params)["id"] == "1AbCdEfGhIjKlMnOp"
    # generic octet-stream from the download falls back to the filename's type
    assert b"Content-Type: video/mp4" in multipart_text(upload_request(recorder))


async def test_html_page_instead_of_file(client, recorder: Recorder, public_dns) -> None:
    def responder(r: httpx.Request) -> httpx.Response | None:
        if r.url.host == PUBLIC_IP:
            return httpx.Response(200, headers={"content-type": "text/html"}, content=b"<html>")
        return issue_responder()(r)

    recorder.respond(responder)
    text = await call_error(
        client,
        "attach_file",
        issue_id="LIS-1568",
        filename="hero.mp4",
        url="https://drive.google.com/file/d/1AbCdEfGhIjKlMnOp/view",
    )
    assert "web page, not the file" in text


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("http://example.com/a.png", "Only https"),
        ("ftp://example.com/a.png", "Only https"),
        ("https://user:pw@example.com/a.png", "user name or password"),
        ("https://example.com:8443/a.png", "port (443)"),
        ("https://127.0.0.1/a.png", "private or local"),
        ("https://10.0.0.5/a.png", "private or local"),
        ("https://100.101.102.103/a.png", "private or local"),  # Tailscale / CGNAT
        ("https://169.254.169.254/latest/meta-data", "private or local"),
        ("https://[::1]/a.png", "private or local"),
        ("https://[::ffff:192.168.1.1]/a.png", "private or local"),
        ("https://localhost/a.png", "private or local"),
        ("https://jrg-paperclip.tail0000.ts.net/a.png", "private or local"),
        ("https://intranet/a.png", "private or local"),
    ],
)
async def test_unsafe_links_refused(
    client, recorder: Recorder, public_dns, url: str, message: str
) -> None:
    recorder.respond(issue_responder())
    text = await call_error(client, "attach_file", issue_id="LIS-1568", filename="a.png", url=url)
    assert message in text
    assert not [r for r in recorder.requests if r.method == "POST"]
    assert all(r.url.host == "paperclip.test" for r in recorder.requests)


async def test_host_resolving_to_private_address_refused(
    client, recorder: Recorder, public_dns
) -> None:
    public_dns["sneaky.example.com"] = [PUBLIC_IP, "192.168.1.10"]
    recorder.respond(issue_responder())
    text = await call_error(
        client,
        "attach_file",
        issue_id="LIS-1568",
        filename="a.png",
        url="https://sneaky.example.com/a.png",
    )
    assert "private or local" in text


async def test_redirect_to_private_address_refused(client, recorder: Recorder, public_dns) -> None:
    public_dns["internal.example.com"] = ["10.1.2.3"]

    def responder(r: httpx.Request) -> httpx.Response | None:
        if r.url.host == PUBLIC_IP:
            return httpx.Response(302, headers={"location": "https://internal.example.com/x.png"})
        return issue_responder()(r)

    recorder.respond(responder)
    text = await call_error(
        client, "attach_file", issue_id="LIS-1568", filename="a.png", url="https://ok.example.com/a"
    )
    assert "private or local" in text
    assert not [r for r in recorder.requests if r.url.host == "10.1.2.3"]


async def test_redirect_followed_and_limited(client, recorder: Recorder, public_dns) -> None:
    def responder(r: httpx.Request) -> httpx.Response | None:
        if r.url.host == PUBLIC_IP:
            return httpx.Response(302, headers={"location": "/again"})
        return issue_responder()(r)

    recorder.respond(responder)
    text = await call_error(
        client, "attach_file", issue_id="LIS-1568", filename="a.png", url="https://ok.example.com/a"
    )
    assert "Too many redirects" in text
    assert len([r for r in recorder.requests if r.url.host == PUBLIC_IP]) == 6


async def test_download_size_cap_while_streaming(
    client, recorder: Recorder, public_dns, monkeypatch
) -> None:
    monkeypatch.setenv("PAPERCLIP_MCP_ATTACHMENT_MAX_BYTES", "100")

    def responder(r: httpx.Request) -> httpx.Response | None:
        if r.url.host == PUBLIC_IP:
            # no content-length header: the cap must be enforced while reading
            return httpx.Response(
                200, headers={"content-type": "image/png"}, stream=httpx.ByteStream(b"x" * 500)
            )
        return issue_responder()(r)

    recorder.respond(responder)
    text = await call_error(
        client, "attach_file", issue_id="LIS-1568", filename="a.png", url="https://ok.example.com/a"
    )
    assert "larger than" in text
    assert not [r for r in recorder.requests if r.method == "POST"]


async def test_download_http_error(client, recorder: Recorder, public_dns) -> None:
    def responder(r: httpx.Request) -> httpx.Response | None:
        if r.url.host == PUBLIC_IP:
            return httpx.Response(403)
        return issue_responder()(r)

    recorder.respond(responder)
    text = await call_error(
        client, "attach_file", issue_id="LIS-1568", filename="a.png", url="https://ok.example.com/a"
    )
    assert "HTTP 403" in text


# ── list ───────────────────────────────────────────────────────────────────────


async def test_list_attachments(client, recorder: Recorder) -> None:
    await call(client, "list_attachments", issue_id="LIS-1568")
    assert recorder.last.method == "GET"
    assert recorder.last.url.path == "/api/issues/LIS-1568/attachments"


async def test_tools_registered(client) -> None:
    tools = {t.name for t in await client.list_tools()}
    assert {"attach_file", "list_attachments"} <= tools
