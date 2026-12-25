"""The attachment tools through MCP: requests, results, the embedded resource, limits and scope.

BookStack is faked here; what BookStack stores and returns is proven in
tests/integration/test_attachments.py.
"""

from __future__ import annotations

import base64
import json
from email.message import Message
from email.parser import BytesParser
from typing import Any

import httpx2
import mcp_types
import pytest
from fastmcp import Client

from bookstack_mcp.tools import discover_tools
from bookstack_mcp.tools.attachments import (
    AttachmentContent,
    add_attachment,
    list_attachments,
    read_attachment,
)

from .conftest import BASE_URL, FakeBookStack, MakeServer

TOOLS = [list_attachments, read_attachment, add_attachment]
NAMES = {"list_attachments", "read_attachment", "add_attachment"}
MISSING = {"error": {"code": 404, "message": "The requested resource could not be found."}}
MISSING_PAGE = {"error": {"code": 404, "message": "Page not found."}}
SECRET = "Quarterly salaries"  # noqa: S105 - attachment text that must not leak
PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"


def attachment(attachment_id: int, page_id: int, **fields: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": attachment_id,
        "name": f"File {attachment_id}",
        "extension": "",
        "uploaded_to": page_id,
        "external": False,
        "order": 1,
        "created_at": "2026-10-01T10:00:00.000000Z",
        "updated_at": "2026-10-02T10:00:00.000000Z",
    }
    body.update(fields)
    return body


def file_attachment(
    attachment_id: int, page_id: int, data: bytes, extension: str, **fields: Any
) -> dict[str, Any]:
    name = fields.pop("name", f"file.{extension}")
    url = f"{BASE_URL}/attachments/{attachment_id}"
    return attachment(
        attachment_id,
        page_id,
        name=name,
        extension=extension,
        links={"html": f'<a href="{url}">{name}</a>', "markdown": f"[{name}]({url})"},
        content=base64.b64encode(data).decode("ascii"),
        **fields,
    )


def page(page_id: int, book_id: int) -> dict[str, Any]:
    return {"id": page_id, "name": f"{SECRET} {page_id}", "book_id": book_id, "markdown": SECRET}


def server(make_server: MakeServer, **settings: Any) -> Any:
    return make_server(tools=TOOLS, toolsets="files", **settings)


async def call(srv: Any, tool: str, **args: Any) -> Any:
    async with Client(srv) as mcp:
        return await mcp.call_tool(tool, args)


async def error(srv: Any, tool: str, **args: Any) -> str:
    async with Client(srv) as mcp:
        result = await mcp.call_tool(tool, args, raise_on_error=False)
    assert result.is_error
    return str(result.content[0].text)  # type: ignore[union-attr]


async def listed(srv: Any) -> dict[str, mcp_types.Tool]:
    async with Client(srv) as mcp:
        return {t.name: t for t in await mcp.list_tools()}


def multipart(request: httpx2.Request) -> dict[str, Message]:
    """The parts of a multipart request body, by field name."""
    head = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode()
    message = BytesParser().parsebytes(head + request.content)
    parts = message.get_payload()
    assert isinstance(parts, list)
    return {part.get_param("name", header="content-disposition"): part for part in parts}


# -- toolset and visibility ------------------------------------------------------------


async def test_tools_are_in_the_files_toolset(make_server: MakeServer) -> None:
    assert not NAMES & set(await listed(make_server(tools=discover_tools())))
    tools = await listed(make_server(tools=discover_tools(), toolsets="files"))
    assert set(tools) >= NAMES

    for name in ("list_attachments", "read_attachment"):
        assert tools[name].meta is not None
        assert tools[name].meta["fastmcp"]["tags"] == ["files"]
        assert tools[name].annotations is not None
        assert tools[name].annotations.read_only_hint is True
    add = tools["add_attachment"]
    assert add.meta is not None
    assert sorted(add.meta["fastmcp"]["tags"]) == ["files", "write"]
    assert add.annotations is not None
    assert add.annotations.read_only_hint is False
    assert add.annotations.destructive_hint is False
    assert add.annotations.idempotent_hint is False


async def test_read_only_hides_add_attachment(make_server: MakeServer) -> None:
    assert set(await listed(server(make_server, read_only=True))) == NAMES - {"add_attachment"}


async def test_scope_without_write_hides_add_attachment(make_server: MakeServer) -> None:
    assert set(await listed(server(make_server, scope="book:1=read"))) == NAMES - {"add_attachment"}
    assert set(await listed(server(make_server, scope="book:1=write"))) == NAMES


async def test_read_attachment_advertises_its_output_schema(make_server: MakeServer) -> None:
    tool = (await listed(server(make_server)))["read_attachment"]
    assert tool.output_schema is not None
    assert set(tool.output_schema["properties"]) == set(AttachmentContent.model_fields)
    assert "max_bytes" in tool.input_schema["properties"]


# -- list_attachments ------------------------------------------------------------------


async def test_list_attachments(make_server: MakeServer, fake_bookstack: FakeBookStack) -> None:
    rows = [
        attachment(4, 7, name="Spec", extension="pdf", order=1),
        attachment(5, 7, name="Site", external=True, order=2),
    ]
    fake_bookstack.add("GET", "/api/attachments", {"data": rows, "total": 2})

    result = await call(server(make_server), "list_attachments", page_id=7)

    [request] = fake_bookstack.requests
    assert dict(request.url.params) == {
        "count": "500",
        "sort": "order",
        "filter[uploaded_to]": "7",
    }
    assert result.structured_content == {
        "page_id": 7,
        "attachments": [
            {
                "id": 4,
                "name": "Spec",
                "extension": "pdf",
                "external": False,
                "order": 1,
                "updated_at": "2026-10-02T10:00:00.000000Z",
            },
            {
                "id": 5,
                "name": "Site",
                "extension": "",
                "external": True,
                "order": 2,
                "updated_at": "2026-10-02T10:00:00.000000Z",
            },
        ],
        "total": 2,
        "notes": [],
    }


async def test_list_attachments_says_when_rows_are_left_out(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/attachments", {"data": [attachment(4, 7)], "total": 501})
    result = await call(server(make_server), "list_attachments", page_id=7)
    assert result.structured_content["total"] == 501
    assert result.structured_content["notes"] == ["Showing the first 1 of 501 attachments."]


# -- read_attachment -------------------------------------------------------------------


async def test_read_link_attachment(make_server: MakeServer, fake_bookstack: FakeBookStack) -> None:
    url = f"{BASE_URL}/attachments/5"
    body = attachment(
        5,
        7,
        name="Site",
        external=True,
        links={"html": "", "markdown": f"[Site]({url})"},
        content="https://example.com/doc",
    )
    fake_bookstack.add("GET", "/api/attachments/5", body)

    result = await call(server(make_server), "read_attachment", attachment_id=5)

    out = result.structured_content
    assert (out["returned"], out["link"], out["text"]) == ("link", "https://example.com/doc", None)
    assert (out["url"], out["markdown_link"]) == (url, f"[Site]({url})")
    assert (out["page_id"], out["external"], out["mime_type"]) == (7, True, None)
    assert len(result.content) == 1
    assert json.loads(result.content[0].text) == out
    assert result.data.link == "https://example.com/doc"


@pytest.mark.parametrize(
    ("extension", "mime"),
    [
        ("md", "text/markdown"),
        ("TXT", "text/plain"),
        ("yml", "application/yaml"),
        ("log", "text/plain"),
    ],
)
async def test_read_text_attachment(
    make_server: MakeServer, fake_bookstack: FakeBookStack, extension: str, mime: str
) -> None:
    text = "# Notes\n\nÜber alles.\n"
    body = file_attachment(6, 7, text.encode(), extension)
    fake_bookstack.add("GET", "/api/attachments/6", body)

    result = await call(server(make_server), "read_attachment", attachment_id=6)

    out = result.structured_content
    assert (out["returned"], out["text"], out["mime_type"]) == ("text", text, mime)
    assert out["size_bytes"] == len(text.encode())
    assert out["notes"] == []
    assert len(result.content) == 1


async def test_read_text_attachment_replaces_bytes_that_are_not_utf8(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/attachments/6", file_attachment(6, 7, b"caf\xe9", "csv"))
    out = (await call(server(make_server), "read_attachment", attachment_id=6)).structured_content
    assert out["text"] == "caf�"
    assert "not valid UTF-8" in out["notes"][0]


async def test_read_binary_attachment_is_an_embedded_resource(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/attachments/8", file_attachment(8, 7, PNG, "png"))

    result = await call(server(make_server), "read_attachment", attachment_id=8)

    text, resource = result.content
    assert isinstance(text, mcp_types.TextContent)
    assert json.loads(text.text) == result.structured_content
    assert isinstance(resource, mcp_types.EmbeddedResource)
    blob = resource.resource
    assert isinstance(blob, mcp_types.BlobResourceContents)
    assert base64.b64decode(blob.blob) == PNG
    assert blob.mime_type == "image/png"
    assert blob.uri == f"{BASE_URL}/attachments/8"
    out = result.structured_content
    assert (out["returned"], out["mime_type"], out["size_bytes"]) == ("resource", "image/png", 16)
    assert out["text"] is None
    assert base64.b64encode(PNG).decode() not in json.dumps(out)


async def test_read_file_without_known_extension_is_octet_stream(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/attachments/8", file_attachment(8, 7, b"\x00\x01", ""))
    result = await call(server(make_server), "read_attachment", attachment_id=8)
    assert result.content[1].resource.mime_type == "application/octet-stream"


async def test_read_file_over_max_bytes_returns_details_only(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/attachments/8", file_attachment(8, 7, PNG, "png"))
    fake_bookstack.add("GET", "/api/attachments/6", file_attachment(6, 7, b"x" * 16, "txt"))
    srv = server(make_server)

    binary = await call(srv, "read_attachment", attachment_id=8, max_bytes=15)
    text = await call(srv, "read_attachment", attachment_id=6, max_bytes=15)

    for result in (binary, text):
        out = result.structured_content
        assert len(result.content) == 1
        assert (out["returned"], out["text"], out["size_bytes"]) == ("metadata", None, 16)
        assert out["url"] == f"{BASE_URL}/attachments/{out['id']}"
        assert out["notes"][0].startswith("The file is 16 bytes, over max_bytes (15); open url")


async def test_read_response_over_the_limit_reads_details_from_the_list(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    big = b"x" * 100_000
    fake_bookstack.add("GET", "/api/attachments/8", file_attachment(8, 7, big, "bin"))
    row = attachment(8, 7, name="dump.bin", extension="bin")
    fake_bookstack.add("GET", "/api/attachments", {"data": [row], "total": 1})

    result = await call(server(make_server), "read_attachment", attachment_id=8, max_bytes=10)

    out = result.structured_content
    assert (out["returned"], out["name"], out["size_bytes"]) == ("metadata", "dump.bin", None)
    assert out["markdown_link"] == f"[dump.bin]({BASE_URL}/attachments/8)"
    assert out["notes"][0].startswith("The file is over max_bytes (10); open url")
    assert [r.url.path for r in fake_bookstack.requests] == [
        "/api/attachments/8",
        "/api/attachments",
    ]
    assert dict(fake_bookstack.requests[1].url.params) == {"count": "1", "filter[id]": "8"}


async def test_read_missing_attachment(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/attachments/9", MISSING, status=404)
    message = await error(server(make_server), "read_attachment", attachment_id=9)
    assert message.startswith(
        "BookStack error (HTTP 404): The requested resource could not be found."
    )


async def test_max_bytes_is_capped(make_server: MakeServer) -> None:
    message = await error(
        server(make_server), "read_attachment", attachment_id=8, max_bytes=10_000_001
    )
    assert "max_bytes" in message


# -- add_attachment --------------------------------------------------------------------


async def test_add_link(make_server: MakeServer, fake_bookstack: FakeBookStack) -> None:
    fake_bookstack.add("GET", "/api/pages/7", page(7, 1))
    created = attachment(11, 7, name="Docs", external=True)
    fake_bookstack.add("POST", "/api/attachments", created)

    result = await call(
        server(make_server),
        "add_attachment",
        page_id=7,
        name=" Docs ",
        link=" HTTPS://example.com/Docs?a=1 ",
    )

    post = fake_bookstack.requests[-1]
    assert [r.method for r in fake_bookstack.requests] == ["GET", "POST"]
    assert json.loads(post.content) == {
        "name": "Docs",
        "uploaded_to": 7,
        "link": "https://example.com/Docs?a=1",
    }
    assert result.structured_content == {
        "id": 11,
        "name": "Docs",
        "page_id": 7,
        "external": True,
        "markdown_link": f"[Docs]({BASE_URL}/attachments/11)",
    }


async def test_add_file(make_server: MakeServer, fake_bookstack: FakeBookStack) -> None:
    fake_bookstack.add("GET", "/api/pages/7", page(7, 1))
    fake_bookstack.add("POST", "/api/attachments", attachment(12, 7, name="Logo", extension="png"))

    result = await call(
        server(make_server),
        "add_attachment",
        page_id=7,
        name="Logo",
        file_base64=base64.encodebytes(PNG).decode(),  # with a line break, as some encoders add
        filename="logo.png",
    )

    parts = multipart(fake_bookstack.requests[-1])
    assert set(parts) == {"name", "uploaded_to", "file"}
    assert parts["name"].get_payload(decode=True) == b"Logo"
    assert parts["uploaded_to"].get_payload(decode=True) == b"7"
    assert parts["file"].get_filename() == "logo.png"
    assert parts["file"].get_content_type() == "image/png"
    assert parts["file"].get_payload(decode=True) == PNG
    assert result.structured_content["id"] == 12
    assert result.structured_content["markdown_link"] == f"[Logo]({BASE_URL}/attachments/12)"


async def test_add_file_named_after_the_attachment(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/7", page(7, 1))
    fake_bookstack.add("POST", "/api/attachments", attachment(12, 7))
    await call(
        server(make_server),
        "add_attachment",
        page_id=7,
        name="Q1/Q2 notes.txt",
        file_base64=base64.b64encode(b"notes").decode(),
    )
    assert multipart(fake_bookstack.requests[-1])["file"].get_filename() == "Q1_Q2 notes.txt"


async def test_upload_over_the_limit_is_refused_before_any_request(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    srv = server(make_server, max_upload_bytes=4)
    for size in (5, 100):
        message = await error(
            srv,
            "add_attachment",
            page_id=7,
            name="Big",
            file_base64=base64.b64encode(b"x" * size).decode(),
            filename="big.bin",
        )
        assert message.startswith("The file is larger than this server's upload limit of 4 bytes")
        assert "BOOKSTACK_MCP_MAX_UPLOAD_BYTES" in message
    assert fake_bookstack.requests == []


async def test_upload_at_the_limit_is_sent(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/7", page(7, 1))
    fake_bookstack.add("POST", "/api/attachments", attachment(12, 7))
    srv = server(make_server, max_upload_bytes=4)
    data = base64.b64encode(b"xxxx").decode()
    await call(srv, "add_attachment", page_id=7, name="Fits", file_base64=data, filename="a.bin")
    assert multipart(fake_bookstack.requests[-1])["file"].get_payload(decode=True) == b"xxxx"


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ({}, "Give exactly one of link"),
        ({"link": "https://example.com", "file_base64": "eA=="}, "Give exactly one of link"),
        ({"link": "ftp://example.com/file"}, "link must be an http or https URL"),
        ({"link": "javascript:alert(1)"}, "link must be an http or https URL"),
        ({"link": "https://"}, "link must be an http or https URL"),
        ({"link": "ht\ttps://example.com/a"}, "link must be an http or https URL"),
        ({"link": "https://exa\nmple.com/"}, "link must be an http or https URL"),
        ({"link": "https://example.com", "filename": "a.txt"}, "filename only applies"),
        ({"file_base64": "not base64!"}, "file_base64 is not valid base64"),
        ({"file_base64": "data:text/plain;base64,eA=="}, "file_base64 is not valid base64"),
        ({"file_base64": "eA==", "filename": "../a.txt"}, "filename must be a plain file name"),
        ({"file_base64": "eA==", "filename": "dir\\a.txt"}, "filename must be a plain file name"),
        ({"file_base64": "eA==", "filename": ".."}, "filename must be a plain file name"),
        ({"name": "  ", "link": "https://example.com"}, "name must not be empty"),
    ],
)
async def test_bad_input_is_refused_before_any_request(
    make_server: MakeServer, fake_bookstack: FakeBookStack, args: dict[str, Any], expected: str
) -> None:
    message = await error(server(make_server), "add_attachment", page_id=7, **{"name": "A", **args})
    assert expected in message
    assert fake_bookstack.requests == []


async def test_add_to_a_missing_page_sends_no_upload(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/99", MISSING_PAGE, status=404)
    message = await error(
        server(make_server), "add_attachment", page_id=99, name="A", link="https://example.com"
    )
    assert message.startswith("BookStack error (HTTP 404): Page not found.")
    assert [r.method for r in fake_bookstack.requests] == ["GET"]


async def test_upload_over_bookstack_limit_gets_a_hint(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/7", page(7, 1))
    fake_bookstack.add("POST", "/api/attachments", {"error": "Too large"}, status=413)
    message = await error(
        server(make_server),
        "add_attachment",
        page_id=7,
        name="A",
        file_base64=base64.b64encode(b"data").decode(),
        filename="a.bin",
    )
    assert message.startswith("BookStack error (HTTP 413)")
    assert "Hint:" in message


# -- scope -----------------------------------------------------------------------------

SCOPE = "book:1=read,book:2=write"


@pytest.fixture
def library(fake_bookstack: FakeBookStack) -> FakeBookStack:
    """Pages 10, 20 and 90 in books 1 (read), 2 (write) and 9 (outside); attachment 11 on
    page 10, 91 on page 90 and 98 on the missing page 99. The list answers `filter[id]` and
    `filter[uploaded_to]`."""
    for page_id, book_id in ((10, 1), (20, 2), (90, 9)):
        fake_bookstack.add("GET", f"/api/pages/{page_id}", page(page_id, book_id))
    fake_bookstack.add("GET", "/api/pages/99", MISSING_PAGE, status=404)
    rows = {
        11: file_attachment(11, 10, b"in", "txt"),
        91: file_attachment(91, 90, SECRET.encode(), "txt", name=SECRET),
        98: file_attachment(98, 99, b"x", "txt"),
    }
    for attachment_id, body in rows.items():
        fake_bookstack.add("GET", f"/api/attachments/{attachment_id}", body)
    fake_bookstack.add("GET", "/api/attachments/99", MISSING, status=404)

    def listing(request: httpx2.Request) -> dict[str, Any]:
        params = request.url.params
        found = [
            {k: v for k, v in row.items() if k not in ("content", "links")}
            for row in rows.values()
            if params.get("filter[id]", str(row["id"])) == str(row["id"])
            and params.get("filter[uploaded_to]", str(row["uploaded_to"]))
            == str(row["uploaded_to"])
        ]
        return {"data": found, "total": len(found)}

    fake_bookstack.add("GET", "/api/attachments", listing)
    return fake_bookstack


def sent(fake: FakeBookStack, method: str) -> list[str]:
    return [r.url.path for r in fake.requests if r.method == method]


async def test_read_attachment_outside_fails_like_a_missing_one(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    srv = server(make_server, scope=SCOPE)
    outside = await error(srv, "read_attachment", attachment_id=91)
    missing = await error(srv, "read_attachment", attachment_id=99)
    assert outside == missing
    assert SECRET not in outside
    inside = await call(srv, "read_attachment", attachment_id=11)
    assert inside.structured_content["text"] == "in"


async def test_read_attachment_too_large_outside_fails_like_a_missing_one(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    srv = server(make_server, scope=SCOPE)
    library.add("GET", "/api/attachments/91", file_attachment(91, 90, b"x" * 100_000, "bin"))
    outside = await error(srv, "read_attachment", attachment_id=91, max_bytes=10)
    assert outside == await error(srv, "read_attachment", attachment_id=99)
    assert SECRET not in outside


async def test_read_attachment_on_an_unreadable_page_fails_like_a_missing_one(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    srv = server(make_server, scope=SCOPE)
    assert await error(srv, "read_attachment", attachment_id=98) == await error(
        srv, "read_attachment", attachment_id=99
    )


async def test_read_attachment_checks_the_scope_before_reading_the_content(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    # BookStack fails reading the outside file (its stored file is gone, say): the answer
    # must still be the one for a missing attachment, so the content is never requested.
    library.add("GET", "/api/attachments/91", {"error": "An error occurred"}, status=500)
    srv = server(make_server, scope=SCOPE)
    outside = await error(srv, "read_attachment", attachment_id=91)
    assert outside == await error(srv, "read_attachment", attachment_id=99)
    assert "/api/attachments/91" not in sent(library, "GET")
    assert "/api/attachments/99" not in sent(library, "GET")

    library.requests.clear()
    inside = await call(srv, "read_attachment", attachment_id=11)
    assert inside.structured_content["text"] == "in"
    assert sent(library, "GET") == ["/api/attachments", "/api/pages/10", "/api/attachments/11"]
    assert dict(library.requests[0].url.params) == {"count": "1", "filter[id]": "11"}


async def test_read_attachment_moved_outside_meanwhile_fails_like_a_missing_one(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    # Listed on page 10 (in the scope), but on page 90 by the time its content is read.
    library.add("GET", "/api/attachments/11", file_attachment(11, 90, SECRET.encode(), "txt"))
    srv = server(make_server, scope=SCOPE)
    moved = await error(srv, "read_attachment", attachment_id=11)
    assert moved == await error(srv, "read_attachment", attachment_id=99)
    assert SECRET not in moved


async def test_list_attachments_outside_is_empty(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    srv = server(make_server, scope=SCOPE)
    for page_id in (90, 99):
        out = (await call(srv, "list_attachments", page_id=page_id)).structured_content
        assert out == {"page_id": page_id, "attachments": [], "total": 0, "notes": []}
    assert "/api/attachments" not in sent(library, "GET")
    listed_inside = await call(srv, "list_attachments", page_id=10)
    assert listed_inside.structured_content["total"] == 1
    assert sent(library, "GET")[-2:] == ["/api/pages/10", "/api/attachments"]


async def test_add_attachment_to_a_read_book_is_refused_before_the_upload(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    srv = server(make_server, scope=SCOPE)
    message = await error(srv, "add_attachment", page_id=10, name="A", link="https://example.com")
    assert message.startswith("Book 1 does not allow update on this server")
    assert sent(library, "POST") == []


async def test_add_attachment_outside_fails_like_a_missing_page(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    srv = server(make_server, scope=SCOPE)
    args = {"name": "A", "file_base64": "eA==", "filename": "a.txt"}
    outside = await error(srv, "add_attachment", page_id=90, **args)
    assert outside == await error(srv, "add_attachment", page_id=99, **args)
    assert outside.startswith("BookStack error (HTTP 404): Page not found.")
    assert SECRET not in outside
    assert sent(library, "POST") == []


async def test_add_attachment_to_a_write_book(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    library.add("POST", "/api/attachments", attachment(21, 20, name="A", external=True))
    srv = server(make_server, scope=SCOPE)
    result = await call(srv, "add_attachment", page_id=20, name="A", link="https://example.com")
    assert result.structured_content["id"] == 21
    assert sent(library, "POST") == ["/api/attachments"]
