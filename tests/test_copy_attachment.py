"""Contract tests for copy_attachment, run against a small fake Paperclip API."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from urllib.parse import quote

import httpx
import pytest

from tests.conftest import COMPANY, Recorder, call, call_error

OTHER_COMPANY = "99999999-9999-9999-9999-999999999999"
TARGET_UUID = "44444444-4444-4444-4444-444444444444"
SOURCE_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
NEW_ID = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
COMMENT = "55555555-5555-5555-5555-555555555555"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256))
UPLOAD_PATH = f"/api/companies/{OTHER_COMPANY}/issues/{TARGET_UUID}/attachments"


@dataclass
class FakePaperclip:
    """One stored attachment, one target issue in another company, and working uploads."""

    data: bytes = PNG
    filename: str = "contact-sheet-1s.png"
    content_type: str = "image/png"
    declare_length: bool = True
    corrupt_upload: bool = False
    fail_read_back: bool = False
    stored: dict[str, tuple[bytes, str, str]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.stored[SOURCE_ID] = (self.data, self.filename, self.content_type)

    def __call__(self, r: httpx.Request) -> httpx.Response | None:
        path = r.url.path
        if r.method == "GET" and path in ("/api/issues/LIS-1296", f"/api/issues/{TARGET_UUID}"):
            return httpx.Response(
                200,
                json={"id": TARGET_UUID, "companyId": OTHER_COMPANY, "identifier": "LIS-1296"},
            )
        content = re.fullmatch(r"/api/attachments/([^/]+)/content", path)
        if r.method == "GET" and content:
            return self._content(content.group(1))
        if r.method == "POST" and path == UPLOAD_PATH:
            return self._upload(r)
        return httpx.Response(404, json={"error": "Not found"})

    def _content(self, attachment_id: str) -> httpx.Response:
        if attachment_id not in self.stored:
            return httpx.Response(404, json={"error": "Attachment not found"})
        if attachment_id == NEW_ID and self.fail_read_back:
            return httpx.Response(500, json={"error": "Storage offline"})
        data, name, content_type = self.stored[attachment_id]
        # same header shape as Express res.attachment()
        latin_name = name.encode("latin-1", "replace").decode("latin-1")
        disposition = f'inline; filename="{latin_name}"'
        if latin_name != name or re.search("%[0-9A-Fa-f]{2}", name):
            disposition += f"; filename*=UTF-8''{quote(name)}"
        headers = {
            "content-type": content_type,
            "content-disposition": disposition.encode("latin-1"),
        }
        if self.declare_length:
            headers["content-length"] = str(len(data))
        return httpx.Response(200, headers=headers, stream=httpx.ByteStream(data))

    def _upload(self, r: httpx.Request) -> httpx.Response:
        boundary = r.headers["content-type"].split("boundary=")[1].encode()
        part = next(p for p in r.content.split(b"--" + boundary) if b'name="file"' in p)
        head, _, rest = part.partition(b"\r\n\r\n")
        body = rest[: -len(b"\r\n")]
        name = re.search(rb'filename="([^"]*)"', head).group(1).decode()
        content_type = re.search(rb"Content-Type: ([^\r\n]+)", head).group(1).decode()
        if self.corrupt_upload:
            body = body[:-1] + b"!"
        self.stored[NEW_ID] = (body, name, content_type)
        return httpx.Response(
            201,
            json={
                "id": NEW_ID,
                "originalFilename": name,
                "contentType": content_type,
                "byteSize": len(body),
                "sha256": hashlib.sha256(body).hexdigest(),
            },
        )


def uploads(recorder: Recorder) -> list[httpx.Request]:
    return [r for r in recorder.requests if r.method == "POST"]


async def copy(client, **args):
    return await call(
        client,
        "copy_attachment",
        **{"attachment_id": SOURCE_ID, "target_issue_id": "LIS-1296"} | args,
    )


async def copy_error(client, **args) -> str:
    return await call_error(
        client,
        "copy_attachment",
        **{"attachment_id": SOURCE_ID, "target_issue_id": "LIS-1296"} | args,
    )


# ── happy path ────────────────────────────────────────────────────────────────


async def test_copies_into_the_target_issues_own_company(client, recorder: Recorder) -> None:
    fake = FakePaperclip()
    recorder.respond(fake)
    result = await copy(client)

    assert OTHER_COMPANY != COMPANY  # the configured company is not the target's
    assert [r.url.path for r in uploads(recorder)] == [UPLOAD_PATH]
    assert fake.stored[NEW_ID] == (PNG, "contact-sheet-1s.png", "image/png")
    assert result == {
        "id": NEW_ID,
        "filename": "contact-sheet-1s.png",
        "contentType": "image/png",
        "byteSize": len(PNG),
        "sha256": hashlib.sha256(PNG).hexdigest(),
        "issueIdentifier": "LIS-1296",
        "sourceAttachmentId": SOURCE_ID,
    }


async def test_only_reads_the_two_attachments_and_uploads_once(client, recorder: Recorder) -> None:
    recorder.respond(FakePaperclip())
    await copy(client)
    assert [(r.method, r.url.path) for r in recorder.requests] == [
        ("GET", "/api/issues/LIS-1296"),
        ("GET", f"/api/attachments/{SOURCE_ID}/content"),
        ("POST", UPLOAD_PATH),
        ("GET", f"/api/attachments/{NEW_ID}/content"),
    ]
    assert {r.url.host for r in recorder.requests} == {"paperclip.test"}
    assert {r.headers["Authorization"] for r in recorder.requests} == {"Bearer pcp_board_testkey"}


async def test_comment_id_is_sent(client, recorder: Recorder) -> None:
    recorder.respond(FakePaperclip())
    await copy(client, comment_id=COMMENT)
    body = uploads(recorder)[0].content
    assert b'name="issueCommentId"' in body and COMMENT.encode() in body


@pytest.mark.parametrize("name", ["café – 你好.png", "café.png", "50%20 off; v2.png"])
async def test_unusual_filename_is_kept(client, recorder: Recorder, name: str) -> None:
    recorder.respond(FakePaperclip(filename=name))
    assert (await copy(client))["filename"] == name


# ── content type ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("filename", "stored_type", "expected"),
    [
        ("clip.mp4", "application/octet-stream", "video/mp4"),
        ("receipt.md", "application/octet-stream", "text/markdown"),
        ("notes.md", "text/markdown; charset=utf-8", "text/markdown"),
        ("capture.mjs", "text/javascript", "text/javascript"),  # a stored type is kept as it is
        ("mystery.zzz", "application/octet-stream", "application/octet-stream"),
        ("page.html", "application/octet-stream", "application/octet-stream"),  # never made active
    ],
)
async def test_content_type(client, recorder: Recorder, filename, stored_type, expected) -> None:
    fake = FakePaperclip(filename=filename, content_type=stored_type)
    recorder.respond(fake)
    await copy(client)
    assert fake.stored[NEW_ID][2] == expected


# ── size limit ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("declare_length", [True, False])
async def test_over_the_limit_is_refused_before_upload(
    client, recorder: Recorder, monkeypatch, declare_length
) -> None:
    monkeypatch.setenv("PAPERCLIP_MCP_ATTACHMENT_MAX_BYTES", "100")
    recorder.respond(FakePaperclip(declare_length=declare_length))
    assert "larger than the 100 bytes limit" in await copy_error(client)
    assert not uploads(recorder)


async def test_exactly_ten_megabytes_is_accepted_and_one_more_byte_is_not(
    client, recorder: Recorder
) -> None:
    recorder.respond(FakePaperclip(data=b"x" * (10 * 1024 * 1024)))
    assert (await copy(client))["byteSize"] == 10 * 1024 * 1024
    recorder.responders.clear()
    recorder.requests.clear()
    recorder.respond(FakePaperclip(data=b"x" * (10 * 1024 * 1024 + 1)))
    assert "larger than the 10.0 MB limit" in await copy_error(client)
    assert not uploads(recorder)


# ── verification ──────────────────────────────────────────────────────────────


async def test_hash_mismatch_is_an_error_that_names_the_new_attachment(
    client, recorder: Recorder
) -> None:
    recorder.respond(FakePaperclip(corrupt_upload=True))
    text = await copy_error(client)
    assert "SHA-256" in text and NEW_ID in text


async def test_failed_read_back_says_the_file_was_uploaded(client, recorder: Recorder) -> None:
    recorder.respond(FakePaperclip(fail_read_back=True))
    text = await copy_error(client)
    assert NEW_ID in text and "could not be verified" in text and "Storage offline" in text


# ── errors and refused input ──────────────────────────────────────────────────


async def test_missing_source_attachment(client, recorder: Recorder) -> None:
    recorder.respond(FakePaperclip())
    text = await copy_error(client, attachment_id=NEW_ID)
    assert "HTTP 404" in text and "Attachment not found" in text
    assert not uploads(recorder)


async def test_empty_file_is_refused(client, recorder: Recorder) -> None:
    recorder.respond(FakePaperclip(data=b""))
    assert "empty" in await copy_error(client)
    assert not uploads(recorder)


async def test_redirect_is_not_followed(client, recorder: Recorder) -> None:
    fake = FakePaperclip()

    def responder(r: httpx.Request) -> httpx.Response | None:
        if r.url.path.endswith("/content"):
            return httpx.Response(302, headers={"location": "https://evil.example.com/x"})
        return fake(r)

    recorder.respond(responder)
    assert "HTTP 302" in await copy_error(client)
    assert {r.url.host for r in recorder.requests} == {"paperclip.test"}


@pytest.mark.parametrize(
    "args",
    [
        {"attachment_id": "https://example.com/a.png"},
        {"attachment_id": "../issues/LIS-1"},
        {"attachment_id": r"C:\Users\me\a.png"},
        {"target_issue_id": "../companies"},
        {"target_issue_id": "LIS-1296/comments"},
        {"target_issue_id": ""},
        {"comment_id": "not-a-uuid"},
    ],
)
async def test_bad_ids_never_reach_the_network(client, recorder: Recorder, args) -> None:
    recorder.respond(FakePaperclip())
    assert "must be" in await copy_error(client, **args)
    assert recorder.requests == []


async def test_tool_takes_only_ids(client) -> None:
    tool = next(t for t in await client.list_tools() if t.name == "copy_attachment")
    schema = tool.input_schema if hasattr(tool, "input_schema") else tool.inputSchema
    assert set(schema["properties"]) == {"attachment_id", "target_issue_id", "comment_id"}
    assert set(schema["required"]) == {"attachment_id", "target_issue_id"}
