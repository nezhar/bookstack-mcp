"""export through MCP: MIME types, chunks, the PDF attachment, limits, errors and the scope check.

BookStack is faked here; what BookStack returns is proven in tests/integration/test_export.py.
"""

from __future__ import annotations

import base64
from typing import Any

import httpx2
import pytest
from fastmcp import Client
from mcp_types import BlobResourceContents, EmbeddedResource, TextContent

from bookstack_mcp.tools import export as export_module
from bookstack_mcp.tools.export import SCOPE_CHECK_MAX_READS, export

from .conftest import FakeBookStack, MakeServer

PDF = b"%PDF-1.7\n" + bytes(range(256)) * 4 + b"\n%%EOF"
SECRET = "Quarterly salaries"  # noqa: S105 - page text that must not leak
OUTSIDE = 9001  # a page in book 9, outside the scope
MISSING = 9099
SCOPE = "book:3=read"
FILES = {"toolsets": "files"}


class FileFakeBookStack(FakeBookStack):
    """Adds routes answering with raw bytes labelled application/octet-stream, as exports are."""

    def __init__(self) -> None:
        super().__init__()
        self.files: dict[tuple[str, str], bytes] = {}

    def add_file(self, path: str, body: bytes | str) -> None:
        self.files[("GET", path)] = body.encode() if isinstance(body, str) else body

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        key = (request.method, request.url.path)
        if key in self.files:
            self.requests.append(request)
            return httpx2.Response(
                200,
                content=self.files[key],
                headers={"Content-Type": "application/octet-stream"},
            )
        return super().handler(request)


@pytest.fixture
def fake_bookstack() -> FileFakeBookStack:
    return FileFakeBookStack()


def page(page_id: int, book_id: int = 3, raw_html: str = "<p>Text</p>", **fields: Any) -> Any:
    body = {
        "id": page_id,
        "name": f"Page {page_id}" if book_id == 3 else SECRET,
        "slug": f"page-{page_id}",
        "book_id": book_id,
        "chapter_id": 0,
        "markdown": "",
        "raw_html": raw_html,
        "html": raw_html,
    }
    body.update(fields)
    return body


@pytest.fixture
def library(fake_bookstack: FileFakeBookStack) -> FileFakeBookStack:
    """Page 1, chapter 5 and book 3 (all in book 3), page 9001 in book 9, page 9099 missing."""
    fake = fake_bookstack
    fake.add("GET", "/api/pages/1", page(1, name="Guide", slug="guide"))
    chapter = {"id": 5, "book_id": 3, "name": "Ch", "slug": "ch", "book_slug": "manual"}
    fake.add("GET", "/api/chapters/5", chapter)
    fake.add("GET", "/api/books/3", {"id": 3, "name": "Manual", "slug": "manual"})
    fake.add("GET", f"/api/pages/{OUTSIDE}", page(OUTSIDE, book_id=9, raw_html=f"<p>{SECRET}</p>"))
    fake.add("GET", f"/api/pages/{MISSING}", {"error": {"message": "Page not found."}}, 404)
    fake.add("GET", "/api/pages/99", {"error": {"message": "Page not found."}}, 404)
    missing = {"error": {"message": "The requested resource could not be found."}}
    for path in ("/api/chapters/99", "/api/books/99"):
        fake.add("GET", path, missing, 404)
    fake.add("GET", "/api/chapters/91", {"id": 91, "book_id": 9, "name": SECRET})
    fake.add("GET", "/api/books/9", {"id": 9, "name": SECRET})
    for path in ("/api/pages/1", "/api/chapters/5", "/api/books/3"):
        for fmt in ("markdown", "plaintext", "html"):
            fake.add_file(f"{path}/export/{fmt}", f"{fmt} of {path}")
        fake.add_file(f"{path}/export/pdf", PDF)
    return fake


async def call(server: Any, **args: Any) -> Any:
    async with Client(server) as mcp:
        return await mcp.call_tool("export", args)


async def error(server: Any, **args: Any) -> str:
    async with Client(server) as mcp:
        result = await mcp.call_tool("export", args, raise_on_error=False)
    assert result.is_error
    return str(result.content[0].text)


def exports(fake: FakeBookStack) -> list[str]:
    return [r.url.path for r in fake.requests if "/export/" in r.url.path]


# -- listing ---------------------------------------------------------------------------


async def test_listed_in_the_files_toolset_only(make_server: MakeServer) -> None:
    async with Client(make_server(tools=[export])) as mcp:
        assert "export" not in {t.name for t in await mcp.list_tools()}
    async with Client(make_server(tools=[export], read_only=True, **FILES)) as mcp:
        [tool] = [t for t in await mcp.list_tools() if t.name == "export"]
    assert tool.annotations is not None
    assert tool.annotations.read_only_hint is True
    assert set(tool.input_schema["properties"]) == {"kind", "id", "format", "offset", "max_chars"}
    assert tool.output_schema is not None
    assert {"mime_type", "size_bytes", "next_offset"} <= set(tool.output_schema["properties"])


# -- text formats ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fmt", "mime"),
    [("markdown", "text/markdown"), ("plaintext", "text/plain"), ("html", "text/html")],
)
@pytest.mark.parametrize(
    ("kind", "item_id", "path", "url"),
    [
        ("page", 1, "/api/pages/1", "https://docs.example.com/link/1"),
        ("chapter", 5, "/api/chapters/5", "https://docs.example.com/books/manual/chapter/ch"),
        ("book", 3, "/api/books/3", "https://docs.example.com/books/manual"),
    ],
)
async def test_text_formats_return_text_with_their_mime_type(
    make_server: MakeServer,
    library: FileFakeBookStack,
    fmt: str,
    mime: str,
    kind: str,
    item_id: int,
    path: str,
    url: str,
) -> None:
    result = await call(make_server(tools=[export], **FILES), kind=kind, id=item_id, format=fmt)

    out = result.structured_content
    assert out["mime_type"] == mime
    assert out["content"] == f"{fmt} of {path}"
    assert (out["kind"], out["id"], out["url"]) == (kind, item_id, url)
    assert (out["truncated"], out["next_offset"], out["size_bytes"]) == (False, None, None)
    assert exports(library) == [f"{path}/export/{fmt}"]


async def test_markdown_is_the_default_format(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    result = await call(make_server(tools=[export], **FILES), kind="page", id=1)
    assert result.structured_content["format"] == "markdown"
    assert result.structured_content["name"] == "Guide"


async def test_long_export_pages_through_with_next_offset(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    text = "".join(f"Paragraph {n}: " + "word " * 40 + "\n\n" for n in range(300))
    library.add_file("/api/books/3/export/plaintext", text)
    server = make_server(tools=[export], **FILES)

    parts: list[str] = []
    offset: int | None = 0
    while offset is not None:
        out = (
            await call(
                server, kind="book", id=3, format="plaintext", offset=offset, max_chars=20000
            )
        ).structured_content
        parts.append(out["content"])
        assert out["total_chars"] == len(text)
        offset = out["next_offset"]
        if offset is not None:
            assert out["truncated"] is True
            assert f"offset={offset}" in out["notes"][0]

    assert "".join(parts) == text
    assert len(parts) == 4


async def test_export_requests_get_a_longer_timeout(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    await call(make_server(tools=[export], **FILES), kind="page", id=1, format="pdf")
    timeouts = {r.url.path: r.extensions["timeout"]["read"] for r in library.requests}
    assert timeouts == {"/api/pages/1": 30, "/api/pages/1/export/pdf": 120}


async def test_text_export_over_the_limit_fails(
    make_server: MakeServer, library: FileFakeBookStack, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(export_module, "MAX_TEXT_BYTES", 10)
    message = await error(make_server(tools=[export], **FILES), kind="page", id=1, format="html")
    assert message.startswith("The html export of this page is larger than 10 bytes")
    assert 'Use format "markdown"' in message


# -- PDF -------------------------------------------------------------------------------


async def test_pdf_is_an_embedded_resource(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    result = await call(make_server(tools=[export], **FILES), kind="page", id=1, format="pdf")

    text, attachment = result.content
    assert isinstance(text, TextContent)
    assert isinstance(attachment, EmbeddedResource)
    blob = attachment.resource
    assert isinstance(blob, BlobResourceContents)
    assert blob.mime_type == "application/pdf"
    assert str(blob.uri) == "file:///guide.pdf"
    assert base64.b64decode(blob.blob) == PDF
    out = result.structured_content
    assert (out["mime_type"], out["size_bytes"], out["content"]) == (
        "application/pdf",
        len(PDF),
        "",
    )


async def test_pdf_over_the_limit_fails_with_the_link(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    server = make_server(tools=[export], max_binary_bytes=len(PDF) - 1, **FILES)
    message = await error(server, kind="page", id=1, format="pdf")
    assert message.startswith(f"The PDF export of this page is larger than {len(PDF) - 1} bytes")
    assert "BOOKSTACK_MCP_MAX_BINARY_BYTES" in message
    assert "https://docs.example.com/link/1" in message
    exact = make_server(tools=[export], max_binary_bytes=len(PDF), **FILES)
    assert len((await call(exact, kind="page", id=1, format="pdf")).content) == 2


async def test_an_answer_that_is_no_pdf_fails(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    library.add_file("/api/pages/1/export/pdf", b"<html>error</html>")
    message = await error(make_server(tools=[export], **FILES), kind="page", id=1, format="pdf")
    assert message.startswith("BookStack's PDF export of page 1 did not return a PDF file.")


# -- errors ----------------------------------------------------------------------------


async def test_forbidden_export_names_the_permission(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    forbidden = {"error": {"code": 403, "message": "An error occurred"}}
    library.files.pop(("GET", "/api/pages/1/export/markdown"))
    library.add("GET", "/api/pages/1/export/markdown", forbidden, status=403)
    message = await error(make_server(tools=[export], **FILES), kind="page", id=1)
    assert message.startswith("BookStack error (HTTP 403): An error occurred")
    assert '"Export content" permission (content-export)' in message


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("page", "Page not found."),
        ("chapter", "The requested resource could not be found."),
        ("book", "The requested resource could not be found."),
    ],
)
async def test_missing_item(
    make_server: MakeServer, library: FileFakeBookStack, kind: str, expected: str
) -> None:
    message = await error(make_server(tools=[export], **FILES), kind=kind, id=99)
    assert message.startswith(f"BookStack error (HTTP 404): {expected}")
    assert exports(library) == []


# -- the scope -------------------------------------------------------------------------


@pytest.mark.parametrize(("kind", "outside"), [("page", OUTSIDE), ("chapter", 91), ("book", 9)])
async def test_item_outside_the_scope_fails_like_a_missing_one(
    make_server: MakeServer, library: FileFakeBookStack, kind: str, outside: int
) -> None:
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    for fmt in ("markdown", "pdf"):
        message = await error(server, kind=kind, id=outside, format=fmt)
        assert message == await error(server, kind=kind, id=99, format=fmt)
        assert SECRET not in message
    assert exports(library) == []
    assert "/api/books/9" not in [r.url.path for r in library.requests]


def includer(raw_html: str, fake: FileFakeBookStack, page_id: int = 1) -> None:
    fake.add("GET", f"/api/pages/{page_id}", page(page_id, raw_html=raw_html))


@pytest.mark.parametrize("fmt", ["html", "plaintext", "pdf"])
@pytest.mark.parametrize("target", [OUTSIDE, MISSING, 0, 10**20])
async def test_rendered_export_of_an_include_outside_is_refused(
    make_server: MakeServer, library: FileFakeBookStack, fmt: str, target: int
) -> None:
    includer(f"<p>Before</p><p>{{{{@{target}}}}}</p>", library)
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    message = await error(server, kind="page", id=1, format=fmt)
    assert message.startswith("Export refused: page 1 includes a page (a {{@…}} tag) that is ")
    assert "missing or outside this server's scope" in message
    assert 'Use format "markdown"' in message
    assert str(target) not in message and SECRET not in message
    assert exports(library) == []


async def test_markdown_export_of_a_page_or_chapter_is_not_checked(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    includer(f"<p>{{{{@{OUTSIDE}}}}}</p>", library)
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    await call(server, kind="page", id=1)
    await call(server, kind="chapter", id=5)
    assert [r.url.path for r in library.requests] == [
        "/api/pages/1",
        "/api/pages/1/export/markdown",
        "/api/chapters/5",
        "/api/chapters/5/export/markdown",
    ]


async def test_without_a_scope_nothing_is_checked(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    includer(f"<p>{{{{@{OUTSIDE}}}}}</p>", library)
    result = await call(make_server(tools=[export], **FILES), kind="page", id=1, format="html")
    assert result.structured_content["content"] == "html of /api/pages/1"
    assert [r.url.path for r in library.requests] == ["/api/pages/1", "/api/pages/1/export/html"]


async def test_includes_inside_the_scope_are_allowed(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    includer("<p>{{@2}} and {{@3#bkmrk-a}} and {{@ 2}}</p>", library)
    library.add("GET", "/api/pages/2", page(2, raw_html="<p>Two</p>"))
    library.add("GET", "/api/pages/3", page(3, raw_html='<p id="bkmrk-a">Three</p>'))
    server = make_server(tools=[export], scope=SCOPE, **FILES)

    result = await call(server, kind="page", id=1, format="html")

    assert result.structured_content["content"] == "html of /api/pages/1"
    assert [r.url.path for r in library.requests] == [
        "/api/pages/1",
        "/api/pages/2",
        "/api/pages/3",
        "/api/pages/1/export/html",
    ]


def chain(fake: FileFakeBookStack, length: int, end: int) -> None:
    """Page 1 includes page 2, which includes page 3, ...; the last one includes `end`."""
    for n in range(1, length + 1):
        target = n + 1 if n < length else end
        fake.add("GET", f"/api/pages/{n}", page(n, raw_html=f"<p>{n} {{{{@{target}}}}}</p>"))


async def test_includes_are_followed_as_deep_as_bookstack_resolves_them(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    # The outside page is named in the content of the third pass: BookStack includes it.
    chain(library, 3, OUTSIDE)
    message = await error(server, kind="page", id=1, format="html")
    assert message.startswith("Export refused: page 3 includes a page")
    # One level deeper the tag stays text, so the outside page is never read.
    chain(library, 4, OUTSIDE)
    library.requests.clear()
    await call(server, kind="page", id=1, format="html")
    assert [r.url.path for r in library.requests] == [
        *(f"/api/pages/{n}" for n in range(1, 5)),
        "/api/pages/1/export/html",
    ]


@pytest.mark.parametrize(
    ("host", "included"),
    [
        # Text before a tag joins with what replaces it: "{{@" + "5" + "}}".
        ("<p><b>{{@{{@2#s}}}}{{@3}}</b></p>", '<p id="s">5</p>'),
        # A tag to a missing section leaves "{{" and "@5}}" side by side.
        ("<p><b>{{{{@2#x}}@5}}{{@3}}</b></p>", "<p>Two</p>"),
        # Included content that ends in a tag's start joins with the text after its tag.
        ("<p><b>{{@2#s}}5}}{{@3}}</b></p>", '<p id="s">x{{@</p>'),
    ],
)
async def test_text_that_could_join_into_a_tag_is_refused(
    make_server: MakeServer, library: FileFakeBookStack, host: str, included: str
) -> None:
    includer(host, library)
    library.add("GET", "/api/pages/2", page(2, raw_html=included))
    library.add("GET", "/api/pages/3", page(3, raw_html="<p>Three</p>"))
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    message = await error(server, kind="page", id=1, format="pdf")
    assert message.startswith("Export refused: text around a page include ({{@…}}) in page ")
    assert exports(library) == []


async def test_chapter_export_checks_every_page_of_the_chapter(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    rows = [{"id": 10, "book_id": 3, "chapter_id": 5}, {"id": 11, "book_id": 3, "chapter_id": 5}]
    library.add("GET", "/api/pages", {"data": rows, "total": 2})
    library.add("GET", "/api/pages/10", page(10))
    library.add("GET", "/api/pages/11", page(11, raw_html=f"<p>{{{{@{OUTSIDE}}}}}</p>"))
    server = make_server(tools=[export], scope=SCOPE, **FILES)

    message = await error(server, kind="chapter", id=5, format="plaintext")

    assert message.startswith("Export refused: page 11 includes a page")
    [listing] = [r for r in library.requests if r.url.path == "/api/pages"]
    assert listing.url.params["filter[chapter_id]"] == "5"


@pytest.mark.parametrize("fmt", ["html", "markdown"])
async def test_book_export_checks_its_pages(
    make_server: MakeServer, library: FileFakeBookStack, fmt: str
) -> None:
    rows = [{"id": 20, "book_id": 3, "chapter_id": 0}, {"id": 21, "book_id": 3, "chapter_id": 5}]
    library.add("GET", "/api/pages", {"data": rows, "total": 2})
    library.add("GET", "/api/pages/20", page(20, raw_html=f"<p>{{{{@{OUTSIDE}}}}}</p>"))
    library.add("GET", "/api/pages/21", page(21, raw_html=f"<p>{{{{@{OUTSIDE}}}}}</p>"))
    server = make_server(tools=[export], scope=SCOPE, **FILES)

    message = await error(server, kind="book", id=3, format=fmt)

    assert message.startswith("Export refused: page 20 includes a page")
    [listing] = [r for r in library.requests if r.url.path == "/api/pages"]
    assert listing.url.params["filter[book_id]"] == "3"


async def test_book_markdown_checks_only_top_level_pages_without_markdown(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    rows = [
        {"id": 20, "book_id": 3, "chapter_id": 0},
        {"id": 21, "book_id": 3, "chapter_id": 5},
        {"id": 22, "book_id": 3, "chapter_id": None},
    ]
    tag = f"<p>{{{{@{OUTSIDE}}}}}</p>"
    library.add("GET", "/api/pages", {"data": rows, "total": 3})
    library.add("GET", "/api/pages/20", page(20, raw_html=tag, markdown=f"{{{{@{OUTSIDE}}}}}"))
    library.add("GET", "/api/pages/21", page(21, raw_html=tag))
    library.add("GET", "/api/pages/22", page(22, raw_html="<p>No includes</p>", markdown="0"))
    server = make_server(tools=[export], scope=SCOPE, **FILES)

    result = await call(server, kind="book", id=3)

    assert result.structured_content["content"] == "markdown of /api/books/3"
    read = [r.url.path for r in library.requests if r.url.path.startswith("/api/pages/")]
    assert read == ["/api/pages/20", "/api/pages/22"]
    # The same pages refuse an export that renders them all.
    message = await error(server, kind="book", id=3, format="html")
    assert message.startswith("Export refused: page 20 includes a page")


async def test_book_markdown_refusal_suggests_smaller_exports(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    library.add("GET", "/api/pages", {"data": [{"id": 20, "book_id": 3}], "total": 1})
    library.add("GET", "/api/pages/20", page(20, raw_html=f"<p>{{{{@{OUTSIDE}}}}}</p>"))
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    message = await error(server, kind="book", id=3, format="markdown")
    assert "renders the HTML pages at its top level" in message


async def test_too_many_pages_to_check_are_refused_before_reading_them(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    count = SCOPE_CHECK_MAX_READS + 1
    rows = [{"id": 100 + n, "book_id": 3, "chapter_id": 0} for n in range(count)]
    library.add("GET", "/api/pages", {"data": rows, "total": count})
    server = make_server(tools=[export], scope=SCOPE, **FILES)

    message = await error(server, kind="book", id=3, format="pdf")

    assert message.startswith("Export refused: while BOOKSTACK_MCP_SCOPE is set")
    assert f"more than {SCOPE_CHECK_MAX_READS} page reads" in message
    assert not [r for r in library.requests if r.url.path.startswith("/api/pages/")]
