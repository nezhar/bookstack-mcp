"""export through MCP: MIME types, chunks, the PDF attachment, limits, errors and the scope check.

BookStack is faked here; what BookStack returns is proven in tests/integration/test_export.py.
"""

from __future__ import annotations

import base64
import json
import logging
import threading
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from fastmcp import Client
from mcp_types import BlobResourceContents, EmbeddedResource, TextContent

from bookstack_mcp.client import BookStackClient
from bookstack_mcp.config import GrantEntry
from bookstack_mcp.scope import Scope
from bookstack_mcp.tools import export as export_module
from bookstack_mcp.tools.export import SCOPE_CHECK_MAX_READS, export

from .conftest import FakeBookStack, MakeServer

PDF = b"%PDF-1.7\n" + bytes(range(256)) * 4 + b"\n%%EOF"
SECRET = "Quarterly salaries"  # noqa: S105 - page text that must not leak
OUTSIDE = 9001  # a page in book 9, outside the scope
MISSING = 9099
SCOPE = "book:3=read"
FILES = {"toolsets": "files"}
UPDATED = "2026-12-01T10:00:00.000000Z"
ABOUT = {"description_html": "<p>About.</p>", "updated_at": UPDATED}


class FileFakeBookStack(FakeBookStack):
    """Adds routes answering with raw bytes labelled application/octet-stream, as exports are.

    A callable body is called with the request, to change the library while BookStack exports.
    """

    def __init__(self) -> None:
        super().__init__()
        self.files: dict[tuple[str, str], bytes | Callable[[httpx2.Request], bytes]] = {}
        self.images: list[dict[str, Any]] = []
        self.date: str | None = "Tue, 01 Dec 2026 12:00:00 GMT"
        """The `Date` header of list answers: the web server's time when it answered."""

    def add_file(self, path: str, body: bytes | str | Callable[[httpx2.Request], bytes]) -> None:
        self.files[("GET", path)] = body.encode() if isinstance(body, str) else body

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        key = (request.method, request.url.path)
        if key in self.files:
            self.requests.append(request)
            body = self.files[key]
            return httpx2.Response(
                200,
                content=body(request) if callable(body) else body,
                headers={"Content-Type": "application/octet-stream"},
            )
        response = super().handler(request)
        if self.date and request.url.path in ("/api/pages", "/api/chapters", "/api/books"):
            response.headers["Date"] = self.date
        return response

    def list_items(self, request: httpx2.Request) -> dict[str, Any]:
        """`GET /api/pages`, `/api/chapters` or `/api/books`, from the item routes, with
        BookStack's `filter[...]` equality."""
        prefix = request.url.path + "/"
        fields = ("id", "book_id", "chapter_id", "priority", "updated_at")
        items = [
            {k: body.get(k) for k in fields if k in body}
            for (method, path), (status, body) in self.routes.items()
            if method == "GET" and path.startswith(prefix) and "/" not in path[len(prefix) :]
            if status == 200 and isinstance(body, dict)
        ]
        rows = [row for row in items if matches(row, request)]
        return {"data": rows, "total": len(rows)}

    def list_images(self, request: httpx2.Request) -> dict[str, Any]:
        """`GET /api/image-gallery`; like BookStack's MySQL, `filter[path]` ignores case."""
        wanted = request.url.params.get("filter[path]", "").lower()
        rows = [row for row in self.images if row["path"].lower() == wanted]
        return {"data": rows, "total": len(rows)}

    def add_image(self, path: str, uploaded_to: int) -> None:
        self.images.append({"id": len(self.images) + 1, "path": path, "uploaded_to": uploaded_to})


def matches(row: dict[str, Any], request: httpx2.Request) -> bool:
    filters = [(k[7:-1], v) for k, v in request.url.params.items() if k.startswith("filter[")]
    return all(str(row.get(field)) == value for field, value in filters)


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
        "updated_at": UPDATED,
    }
    body.update(fields)
    return body


@pytest.fixture
def library(fake_bookstack: FileFakeBookStack) -> FileFakeBookStack:
    """Page 1, chapter 5 and book 3 (all in book 3), page 9001 in book 9, page 9099 missing."""
    fake = fake_bookstack
    for items in ("pages", "chapters", "books"):
        fake.add("GET", f"/api/{items}", fake.list_items)
    fake.add("GET", "/api/image-gallery", fake.list_images)
    fake.add("GET", "/api/pages/1", page(1, name="Guide", slug="guide"))
    chapter = {"id": 5, "book_id": 3, "name": "Ch", "slug": "ch", "book_slug": "manual"}
    fake.add("GET", "/api/chapters/5", {**chapter, **ABOUT})
    fake.add("GET", "/api/books/3", {"id": 3, "name": "Manual", "slug": "manual", **ABOUT})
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
    assert exports(library) == ["/api/books/3/export/plaintext"]


# -- exports read in chunks ---------------------------------------------------------------

FIRST = "First export: " + "a" * 40
SECOND = "Second export: " + "b" * 40
ITEMS = [("page", 1), ("chapter", 5), ("book", 3)]


def two_exports(fake: FileFakeBookStack, path: str) -> None:
    """Export `FIRST` at the first request for `path`, `SECOND` at each later one."""

    def answer(request: httpx2.Request) -> bytes:
        return (SECOND if f"/api{path}" in exports(fake)[:-1] else FIRST).encode()

    fake.add_file(f"/api{path}", answer)


async def chunks(server: Any, *offsets: int, **args: Any) -> list[dict[str, Any]]:
    """The structured results for `offsets`, 10 characters each."""
    return [
        (await call(server, offset=offset, max_chars=10, **args)).structured_content
        for offset in offsets
    ]


@pytest.mark.parametrize("fmt", ["markdown", "plaintext", "html"])
@pytest.mark.parametrize(("kind", "item_id"), ITEMS)
async def test_later_chunks_come_from_the_export_of_the_first(
    make_server: MakeServer, library: FileFakeBookStack, kind: str, item_id: int, fmt: str
) -> None:
    two_exports(library, f"/{kind}s/{item_id}/export/{fmt}")
    server = make_server(tools=[export], **FILES)

    outs = await chunks(server, 0, 10, 20, kind=kind, id=item_id, format=fmt)

    assert "".join(out["content"] for out in outs) == FIRST[:30]
    assert len(exports(library)) == 1
    assert not [note for out in outs for note in out["notes"] if "new export" in note]


async def test_offset_0_makes_a_new_export(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    two_exports(library, "/books/3/export/markdown")
    server = make_server(tools=[export], **FILES)
    outs = await chunks(server, 0, 0, 10, kind="book", id=3)
    assert [out["content"] for out in outs] == [FIRST[:10], SECOND[:10], SECOND[10:20]]


def later(fields: dict[str, Any]) -> dict[str, Any]:
    return {**fields, "updated_at": "2026-12-01T10:00:01.000000Z"}


def change_page(fake: FileFakeBookStack, page_id: int, **fields: Any) -> None:
    _status, body = fake.routes[("GET", f"/api/pages/{page_id}")]
    fake.add("GET", f"/api/pages/{page_id}", {**body, **fields})


CHANGES: dict[str, Callable[[FileFakeBookStack], None]] = {
    "page-edited": lambda fake: change_page(fake, 20, **later({})),
    "page-moved-to-chapter": lambda fake: change_page(fake, 20, chapter_id=5),
    # BookStack's sort keeps updated_at.
    "page-sorted": lambda fake: change_page(fake, 20, priority=3),
    "page-added": lambda fake: fake.add("GET", "/api/pages/21", page(21, chapter_id=5)),
    "page-removed": lambda fake: fake.routes.pop(("GET", "/api/pages/20")),
    "chapter-edited": lambda fake: fake.add(
        "GET", "/api/chapters/5", later(fake.routes[("GET", "/api/chapters/5")][1])
    ),
    "chapter-sorted": lambda fake: fake.add(
        "GET", "/api/chapters/5", {**fake.routes[("GET", "/api/chapters/5")][1], "priority": 2}
    ),
    "book-edited": lambda fake: fake.add(
        "GET", "/api/books/3", later(fake.routes[("GET", "/api/books/3")][1])
    ),
}


@pytest.mark.parametrize(
    ("kind", "item_id", "change"),
    [
        pytest.param("page", 1, lambda fake: change_page(fake, 1, **later({})), id="page"),
        *[
            pytest.param("chapter", 5, CHANGES[name], id=f"chapter-{name}")
            for name in ("page-edited", "page-sorted", "page-added", "page-removed")
        ],
        pytest.param("chapter", 5, CHANGES["chapter-edited"], id="chapter-edited"),
        *[pytest.param("book", 3, change, id=f"book-{name}") for name, change in CHANGES.items()],
    ],
)
async def test_a_change_brings_a_new_export(
    make_server: MakeServer,
    library: FileFakeBookStack,
    kind: str,
    item_id: int,
    change: Callable[[FileFakeBookStack], None],
) -> None:
    library.add("GET", "/api/pages/20", page(20, chapter_id=5 if kind == "chapter" else 0))
    two_exports(library, f"/{kind}s/{item_id}/export/markdown")
    server = make_server(tools=[export], **FILES)
    [first] = await chunks(server, 0, kind=kind, id=item_id)

    change(library)
    [second] = await chunks(server, 10, kind=kind, id=item_id)

    assert (first["content"], second["content"]) == (FIRST[:10], SECOND[10:20])
    assert "changed since the export earlier chunks came from" in second["notes"][0]
    assert "read again from offset=0" in second["notes"][0]


async def test_a_first_call_with_an_offset_says_no_export_was_kept(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    [out] = await chunks(make_server(tools=[export], **FILES), 10, kind="page", id=1)
    assert out["notes"][0].startswith("This chunk comes from a new export: the server had no")
    assert "not the one earlier chunks came from" not in out["notes"][0]


async def test_an_export_no_longer_kept_is_made_again(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    for kind, item_id in ITEMS:
        two_exports(library, f"/{kind}s/{item_id}/export/markdown")
    server = make_server(tools=[export], **FILES)
    for kind, item_id in ITEMS:  # two are kept: the page's export makes room
        await chunks(server, 0, kind=kind, id=item_id)

    [out] = await chunks(server, 10, kind="page", id=1)

    assert out["content"] == SECOND[10:20]
    assert out["notes"][0].startswith("This chunk comes from a new export: the server had no")
    assert (
        "it keeps its 2 latest, each for 10 minutes after its last chunk was read"
        in (out["notes"][0])
    )
    [kept] = await chunks(server, 10, kind="book", id=3)
    assert kept["content"] == FIRST[10:20]


def many_pages(fake: FileFakeBookStack, total: int) -> list[httpx2.Request]:
    """`total` pages in book 3, listed `count` at a time from `offset`; returns the requests."""
    rows = [{"id": 100 + n, "book_id": 3, "updated_at": UPDATED} for n in range(total)]
    asked: list[httpx2.Request] = []

    def listed(request: httpx2.Request) -> dict[str, Any]:
        asked.append(request)
        start = int(request.url.params.get("offset", "0"))
        count = int(request.url.params["count"])
        return {"data": rows[start : start + count], "total": total}

    fake.add("GET", "/api/pages", listed)
    return asked


async def test_an_export_of_a_book_with_more_pages_than_one_list_answer_holds_is_kept(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    asked = many_pages(library, 1200)
    two_exports(library, "/books/3/export/markdown")
    server = make_server(tools=[export], **FILES)
    outs = await chunks(server, 0, 10, kind="book", id=3)
    assert [out["content"] for out in outs] == [FIRST[:10], FIRST[10:20]]
    assert [r.url.params.get("offset") for r in asked] == ["0", "500", "1000"] * 2


@pytest.mark.parametrize(
    "unclear",
    [
        # More pages than ten list answers hold.
        lambda fake: many_pages(fake, 5001),
        # A page without a change time.
        lambda fake: fake.add("GET", "/api/pages/20", page(20, updated_at=None)),
        lambda fake: fake.add("GET", "/api/books/3", {"id": 3, "name": "Manual", "slug": "m"}),
    ],
)
async def test_an_export_whose_state_is_unclear_is_not_kept(
    make_server: MakeServer, library: FileFakeBookStack, unclear: Callable[..., None]
) -> None:
    library.add("GET", "/api/pages/20", page(20))
    unclear(library)
    two_exports(library, "/books/3/export/markdown")
    server = make_server(tools=[export], **FILES)
    outs = await chunks(server, 0, 10, kind="book", id=3)
    assert [out["content"] for out in outs] == [FIRST[:10], SECOND[10:20]]
    assert "This export is not kept for later chunks" in outs[0]["notes"][1]


async def test_an_export_longer_than_the_limit_once_encoded_is_not_kept(
    make_server: MakeServer, library: FileFakeBookStack, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Bytes that do not decode as UTF-8 become replacement characters, three bytes each.
    monkeypatch.setattr(export_module, "MAX_TEXT_BYTES", 100)
    library.add_file("/api/pages/1/export/markdown", b"\xff" * 60)
    server = make_server(tools=[export], **FILES)
    outs = await chunks(server, 0, 10, kind="page", id=1)
    assert [out["content"] for out in outs] == ["\ufffd" * 10] * 2
    assert outs[0]["notes"][1].startswith("This export is not kept for later chunks")
    assert len(exports(library)) == 2


@pytest.mark.parametrize(
    ("kind", "item_id", "scoped"),
    [
        ("page", 1, False),
        ("page", 1, True),
        ("chapter", 5, False),
        ("book", 3, False),
    ],
)
@pytest.mark.parametrize(
    ("updated", "kept"),
    [
        # The list answers say 12:00:00; BookStack's own clock may lag two seconds behind.
        ("2026-12-01T11:59:58.000000Z", False),
        ("2026-12-01T11:59:56.000000Z", True),
    ],
)
async def test_an_export_made_within_seconds_of_a_change_is_not_kept(
    make_server: MakeServer,
    library: FileFakeBookStack,
    kind: str,
    item_id: int,
    scoped: bool,
    updated: str,
    kept: bool,
) -> None:
    # A change later in the same second would leave the change time, and so the state, as it
    # is: the page itself, or page 20 in the chapter and the book.
    library.add("GET", "/api/pages/20", page(20, chapter_id=5))
    change_page(library, 1 if kind == "page" else 20, updated_at=updated)
    two_exports(library, f"/{kind}s/{item_id}/export/markdown")
    server = make_server(tools=[export], **FILES, **({"scope": SCOPE} if scoped else {}))

    first, second = await chunks(server, 0, 10, kind=kind, id=item_id)

    if kept:
        assert (second["content"], len(exports(library))) == (FIRST[10:20], 1)
    else:
        assert second["content"] == SECOND[10:20]
        assert "changed a moment ago" in first["notes"][1]


@pytest.mark.parametrize(("seconds", "kept"), [(1, True), (15, False)])
async def test_a_list_read_after_the_export_counts_back_by_the_time_it_took(
    make_server: MakeServer,
    library: FileFakeBookStack,
    monkeypatch: pytest.MonkeyPatch,
    seconds: float,
    kept: bool,
) -> None:
    # The page changed ten seconds before the list answer read after the export; an export
    # that took fifteen seconds may have been made in that second.
    change_page(library, 1, updated_at="2026-12-01T11:59:50.000000Z")
    clock = [0.0]
    monkeypatch.setattr(export_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    def answer(request: httpx2.Request) -> bytes:
        clock[0] += seconds
        return (FIRST if len(exports(library)) == 1 else SECOND).encode()

    library.add_file("/api/pages/1/export/markdown", answer)
    server = make_server(tools=[export], **FILES)
    _first, second = await chunks(server, 0, 10, kind="page", id=1)
    assert second["content"] == (FIRST if kept else SECOND)[10:20]


async def test_a_long_list_under_a_scope_is_not_paged_for_a_kept_export(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    # Between two answers read by offset, a page moving out of the chapter and another moving
    # in could leave the list as it was: a later chunk compares one answer, and with more pages
    # than that makes a new export, which the check then refuses.
    library.add("GET", "/api/pages/20", page(20, chapter_id=5))
    two_exports(library, "/chapters/5/export/html")
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    await chunks(server, 0, kind="chapter", id=5, format="html")
    asked = many_pages(library, 600)

    message = await error(server, kind="chapter", id=5, format="html", offset=10, max_chars=10)

    assert f"covers more than {SCOPE_CHECK_MAX_READS} pages" in message
    paged = [r.url.params.get("offset") for r in asked if r.url.params["count"] == "500"]
    assert paged == ["0"]


@pytest.mark.parametrize("kind", ["chapter", "book"])
async def test_an_export_that_fits_one_chunk_lists_nothing_more(
    make_server: MakeServer, library: FileFakeBookStack, kind: str
) -> None:
    item_id = {"chapter": 5, "book": 3}[kind]
    await call(make_server(tools=[export], **FILES), kind=kind, id=item_id)
    paths = [r.url.path for r in library.requests]
    assert paths == [f"/api/{kind}s/{item_id}", f"/api/{kind}s/{item_id}/export/markdown"]


async def test_a_later_chunk_under_a_scope_comes_from_the_checked_export(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    library.add("GET", "/api/pages/20", page(20))
    two_exports(library, "/books/3/export/html")
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    await chunks(server, 0, kind="book", id=3, format="html")
    before = len(library.requests)

    [out] = await chunks(server, 10, kind="book", id=3, format="html")

    assert out["content"] == FIRST[10:20]
    # The book is read and checked against the scope again, and its pages and chapters are
    # listed as before the export; their content is not read again.
    paths = [r.url.path for r in library.requests[before:]]
    assert paths == ["/api/books/3", "/api/pages", "/api/chapters"]

    # A page moved to another book, keeping its change time: a new export, checked again.
    change_page(library, 20, book_id=9)
    [out] = await chunks(server, 20, kind="book", id=3, format="html")
    assert out["content"] == SECOND[20:30]
    assert "/api/pages/1" in [r.url.path for r in library.requests[before + 3 :]]


@pytest.mark.parametrize(
    ("kind", "item_id", "fmt"), [("chapter", 5, "html"), ("page", 1, "markdown")]
)
async def test_a_later_chunk_of_an_item_moved_out_of_the_scope_fails(
    make_server: MakeServer, library: FileFakeBookStack, kind: str, item_id: int, fmt: str
) -> None:
    two_exports(library, f"/{kind}s/{item_id}/export/{fmt}")
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    await chunks(server, 0, kind=kind, id=item_id, format=fmt)
    _status, body = library.routes[("GET", f"/api/{kind}s/{item_id}")]
    library.add("GET", f"/api/{kind}s/{item_id}", {**body, "book_id": 9})  # same change time

    message = await error(server, kind=kind, id=item_id, format=fmt, offset=10, max_chars=10)

    assert message == await error(server, kind=kind, id=99, format=fmt)
    assert len(exports(library)) == 1


async def test_a_pdf_is_not_kept(make_server: MakeServer, library: FileFakeBookStack) -> None:
    server = make_server(tools=[export], **FILES)
    for offset in (0, 10):
        await call(server, kind="page", id=1, format="pdf", offset=offset)
    assert exports(library) == ["/api/pages/1/export/pdf"] * 2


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
    for fmt in ("markdown", "pdf") if kind == "page" else ("html",):
        message = await error(server, kind=kind, id=outside, format=fmt)
        assert message == await error(server, kind=kind, id=99, format=fmt)
        assert SECRET not in message
    assert exports(library) == []
    assert "/api/books/9" not in [r.url.path for r in library.requests]


NO_PAGE_IDS = [
    pytest.param(kind, item_id, fmt, id=f"{kind}-{fmt}")
    for kind, item_id in (("chapter", 5), ("book", 3))
    for fmt in ("markdown", "plaintext", "pdf")
]


@pytest.mark.parametrize("offset", [0, 10])
@pytest.mark.parametrize(("kind", "item_id", "fmt"), NO_PAGE_IDS)
async def test_a_chapter_or_book_export_without_page_ids_is_refused_under_a_scope(
    make_server: MakeServer,
    library: FileFakeBookStack,
    kind: str,
    item_id: int,
    fmt: str,
    offset: int,
) -> None:
    # It does not show which pages it holds, so a page moved into the item and out again
    # while BookStack makes it could not be told from the pages the check read.
    server = make_server(tools=[export], scope=SCOPE, **FILES)

    message = await error(server, kind=kind, id=item_id, format=fmt, offset=offset)

    assert message.startswith(
        f"Export refused: while this server has a grant, a {kind} is exported only in "
        f'format "html". Its "{fmt}" export does not show which pages it holds'
    )
    assert f'Use format "html" for the {kind}' in message
    assert 'or export its pages one at a time (kind "page")' in message
    # Refused before anything is read: the answer tells nothing about the item.
    assert library.requests == []
    assert message == await error(server, kind=kind, id=99, format=fmt, offset=offset)


@pytest.mark.parametrize(("kind", "item_id", "fmt"), NO_PAGE_IDS)
async def test_a_chapter_or_book_exports_in_every_format_without_a_scope(
    make_server: MakeServer, library: FileFakeBookStack, kind: str, item_id: int, fmt: str
) -> None:
    result = await call(make_server(tools=[export], **FILES), kind=kind, id=item_id, format=fmt)
    assert result.structured_content["format"] == fmt
    assert exports(library) == [f"/api/{kind}s/{item_id}/export/{fmt}"]


async def test_under_a_scope_pages_export_in_every_format_and_chapters_and_books_as_html(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    library.add("GET", "/api/pages/20", page(20, chapter_id=5))
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    formats = ("markdown", "plaintext", "html", "pdf")
    for fmt in formats:
        await call(server, kind="page", id=1, format=fmt)
    for kind, item_id in (("chapter", 5), ("book", 3)):
        out = (await call(server, kind=kind, id=item_id, format="html")).structured_content
        assert out["content"] == f"html of /api/{kind}s/{item_id}"
    assert exports(library) == [
        *(f"/api/pages/1/export/{fmt}" for fmt in formats),
        "/api/chapters/5/export/html",
        "/api/books/3/export/html",
    ]


def includer(raw_html: str, fake: FileFakeBookStack, page_id: int = 1, **fields: Any) -> None:
    fake.add("GET", f"/api/pages/{page_id}", page(page_id, raw_html=raw_html, **fields))


MAY_INCLUDE = [
    pytest.param({"raw_html": f"<p>{{{{@{OUTSIDE}}}}}</p>"}, id="outside"),
    pytest.param({"raw_html": "<p>{{@2}}</p>"}, id="inside"),
    # BookStack reads the id with PHP's intval: page 2000, outside, though page 2 is inside.
    pytest.param({"raw_html": "<p>{{@2e3}}</p>"}, id="exponent"),
    # libxml2 leaves the stray end tag out of the text: "{{@5}}".
    pytest.param({"raw_html": "<p>{{@</span>5}}</p>"}, id="split"),
    pytest.param({"raw_html": "<p>{&#xD800;{@5}}</p>"}, id="dropped-reference"),
    # libxml2 drops a reference without digits: "{{@9001}}".
    pytest.param({"raw_html": "<p>{&#;{@9001}}</p>"}, id="empty-reference"),
    pytest.param({"raw_html": "<p>{&#x;{@9001}}</p>"}, id="empty-hex-reference"),
    pytest.param({"raw_html": '<meta charset="utf-7"><p>+AHsAew-@5}}</p>'}, id="utf-7"),
    pytest.param({"raw_html": "<p>x</p>", "markdown": f"{{{{@{OUTSIDE}}}}}"}, id="markdown"),
]


@pytest.mark.parametrize("fmt", ["html", "plaintext", "pdf"])
@pytest.mark.parametrize("fields", MAY_INCLUDE)
async def test_rendered_export_of_a_page_that_may_include_is_refused(
    make_server: MakeServer, library: FileFakeBookStack, fmt: str, fields: dict[str, Any]
) -> None:
    fields = dict(fields)
    includer(fields.pop("raw_html"), library, **fields)
    library.add("GET", "/api/pages/2", page(2))
    server = make_server(tools=[export], scope=SCOPE, **FILES)

    message = await error(server, kind="page", id=1, format=fmt)

    assert message.startswith("Export refused: page 1 may contain a page include ({{@…}})")
    assert 'Use format "markdown" for a page instead' in message
    assert str(OUTSIDE) not in message and SECRET not in message
    # No included page is read: the content alone decides.
    assert [r.url.path for r in library.requests] == ["/api/pages/1", "/api/pages", "/api/pages/1"]


async def test_page_without_stored_content_is_refused(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    body = page(1)
    del body["raw_html"]
    library.add("GET", "/api/pages/1", body)
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    message = await error(server, kind="page", id=1, format="html")
    assert message.startswith("Export refused: BookStack did not return the stored content of ")
    assert exports(library) == []


async def test_rendered_export_without_includes_is_allowed(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    includer("<p>See {x} and @5}}.</p>", library)
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    result = await call(server, kind="page", id=1, format="html")
    assert result.structured_content["content"] == "html of /api/pages/1"
    # The page is listed, then read; after the export it is listed again, to see that it did
    # not change meanwhile.
    assert [r.url.path for r in library.requests] == [
        "/api/pages/1",
        "/api/pages",
        "/api/pages/1",
        "/api/pages/1/export/html",
        "/api/pages",
    ]
    assert library.requests[1].url.params["filter[id]"] == "1"
    assert library.requests[-1].url.params["filter[id]"] == "1"


@pytest.mark.parametrize("fmt", ["html", "pdf"])
async def test_charset_in_the_text_is_exported(
    make_server: MakeServer, library: FileFakeBookStack, fmt: str
) -> None:
    # Only a <meta> element changes the encoding; the word alone is common in technical pages.
    includer("<p>Content-Type: text/html; charset=utf-8</p><p>DEFAULT CHARSET=utf8mb4</p>", library)
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    result = await call(server, kind="page", id=1, format=fmt)
    assert result.structured_content["format"] == fmt


def edit_during_export(
    fake: FileFakeBookStack, path: str, edit: Callable[[], None]
) -> Callable[[httpx2.Request], bytes]:
    """An export answer that first changes the library, as a concurrent edit would."""

    def answer(request: httpx2.Request) -> bytes:
        edit()
        return PDF if path.endswith("/pdf") else f"export of {path}".encode()

    fake.add_file(path, answer)
    return answer


@pytest.mark.parametrize(
    ("kind", "item_id", "edit", "fmt"),
    [
        # Someone adds an include to the page while BookStack renders it.
        pytest.param("page", 1, "include", "html", id="page-edited"),
        pytest.param("page", 1, "include", "pdf", id="page-edited-pdf"),
        pytest.param("chapter", 5, "include", "html", id="chapter-page-edited"),
        pytest.param("book", 3, "include", "html", id="book-page-edited"),
        # A page joins the book, or a page is moved into the chapter.
        pytest.param("book", 3, "new-page", "html", id="book-page-added"),
        pytest.param("chapter", 5, "new-page", "html", id="chapter-page-added"),
    ],
)
async def test_export_is_thrown_away_when_its_pages_change_meanwhile(
    make_server: MakeServer,
    library: FileFakeBookStack,
    kind: str,
    item_id: int,
    edit: str,
    fmt: str,
) -> None:
    library.add("GET", "/api/pages/10", page(10, chapter_id=5))
    tag = f"<p>{{{{@{OUTSIDE}}}}}</p>"

    def change() -> None:
        if edit == "include":
            later = "2026-12-01T10:00:01.000000Z"
            library.add(
                "GET", "/api/pages/10", page(10, raw_html=tag, chapter_id=5, updated_at=later)
            )
            library.add("GET", "/api/pages/1", page(1, raw_html=tag, updated_at=later))
        else:
            library.add("GET", "/api/pages/12", page(12, raw_html=tag, chapter_id=5))

    edit_during_export(library, f"/api/{kind}s/{item_id}/export/{fmt}", change)
    server = make_server(tools=[export], scope=SCOPE, **FILES)

    message = await error(server, kind=kind, id=item_id, format=fmt)

    what = "this page" if kind == "page" else f"pages in this {kind}"
    assert message.startswith(f"Export refused: {what} changed while BookStack made the export")
    assert message.endswith("Try again.")
    assert "export of" not in message


async def test_pages_without_an_update_time_are_not_trusted(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    includer("<p>Text</p>", library, updated_at=None)
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    message = await error(server, kind="page", id=1, format="html")
    assert message.startswith("Export refused: BookStack did not say when page 1 last changed")
    assert exports(library) == []


# The web server's time on the list answer: the second in which every page was last updated,
# by BookStack's clock, then that second as the web server may see it while BookStack's clock
# runs up to two seconds behind, then three seconds later.
SAME_SECOND = "Tue, 01 Dec 2026 10:00:00 GMT"
SKEWED = ["Tue, 01 Dec 2026 10:00:01 GMT", "Tue, 01 Dec 2026 10:00:02 GMT"]
SETTLED = "Tue, 01 Dec 2026 10:00:03 GMT"


@pytest.mark.parametrize(
    ("kind", "item_id", "fmt", "where"),
    [
        ("page", 1, "html", "page 1"),
        ("page", 1, "plaintext", "page 1"),
        ("page", 1, "pdf", "page 1"),
        ("chapter", 5, "html", "page 20"),
        ("book", 3, "html", "page 1"),
    ],
)
async def test_page_updated_in_the_second_it_is_read_is_refused(
    make_server: MakeServer,
    library: FileFakeBookStack,
    kind: str,
    item_id: int,
    fmt: str,
    where: str,
) -> None:
    # A second edit within the same second would keep updated_at, so the check after the
    # export could not see it.
    library.add("GET", "/api/pages/20", page(20, chapter_id=5))
    library.date = SAME_SECOND
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    message = await error(server, kind=kind, id=item_id, format=fmt)
    assert message.startswith(f"Export refused: {where} changed a moment ago")
    assert "Try again in a few seconds." in message
    assert exports(library) == []


@pytest.mark.parametrize("date", SKEWED)
async def test_page_updated_two_seconds_before_the_server_time_is_refused(
    make_server: MakeServer, library: FileFakeBookStack, date: str
) -> None:
    # The Date header comes from the web server in front of BookStack, whose clock may run a
    # little ahead of the one BookStack stamps updated_at with.
    library.date = date
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    message = await error(server, kind="page", id=1, format="html")
    assert message.startswith("Export refused: page 1 changed a moment ago")
    assert exports(library) == []


async def test_list_answer_without_a_date_is_refused(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    library.date = None
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    message = await error(server, kind="page", id=1, format="html")
    assert message.startswith("Export refused: BookStack's answer had no Date header")
    assert "Try again in a few seconds" in message
    assert exports(library) == []


@pytest.mark.parametrize("row", [{"book_id": 3}, {"id": None, "book_id": 3}])
async def test_listed_page_without_an_id_is_refused(
    make_server: MakeServer, library: FileFakeBookStack, row: dict[str, Any]
) -> None:
    library.add("GET", "/api/pages", {"data": [row], "total": 1})
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    message = await error(server, kind="page", id=1, format="html")
    assert message.startswith("Export refused: BookStack listed a page without an id")
    assert exports(library) == []


async def test_description_updated_in_the_second_it_is_read_is_refused(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    library.add("GET", "/api/pages/20", page(20, chapter_id=5, updated_at="2026-11-30T08:00:00Z"))
    library.date = SAME_SECOND
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    message = await error(server, kind="chapter", id=5, format="html")
    assert message.startswith("Export refused: chapter 5 changed a moment ago")
    assert exports(library) == []


async def test_page_updated_three_seconds_before_the_server_time_is_exported(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    library.date = SETTLED
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    result = await call(server, kind="page", id=1, format="html")
    assert result.structured_content["content"] == "html of /api/pages/1"


async def test_markdown_export_of_a_page_is_not_checked(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    includer(f"<p>{{{{@{OUTSIDE}}}}}</p>", library)
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    await call(server, kind="page", id=1)
    assert [r.url.path for r in library.requests] == [
        "/api/pages/1",
        "/api/pages/1/export/markdown",
    ]


async def test_without_a_scope_nothing_is_checked(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    includer(f"<p>{{{{@{OUTSIDE}}}}}</p>", library)
    result = await call(make_server(tools=[export], **FILES), kind="page", id=1, format="html")
    assert result.structured_content["content"] == "html of /api/pages/1"
    assert [r.url.path for r in library.requests] == ["/api/pages/1", "/api/pages/1/export/html"]


async def test_chapter_export_checks_every_page_of_the_chapter(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    library.add("GET", "/api/pages/10", page(10, chapter_id=5))
    tag = f"<p>{{{{@{OUTSIDE}}}}}</p>"
    library.add("GET", "/api/pages/11", page(11, raw_html=tag, chapter_id=5))
    server = make_server(tools=[export], scope=SCOPE, **FILES)

    message = await error(server, kind="chapter", id=5, format="html")

    assert message.startswith("Export refused: page 11 may contain a page include")
    [listing] = [r for r in library.requests if r.url.path == "/api/pages"]
    assert listing.url.params["filter[chapter_id]"] == "5"


@pytest.mark.parametrize(
    "fields",
    [
        # In a chapter the token cannot see: BookStack shows the page at the book's top level.
        pytest.param({"chapter_id": 77}, id="hidden-chapter"),
        pytest.param({"chapter_id": 5}, id="chapter"),
        pytest.param({"markdown": f"{{{{@{OUTSIDE}}}}}"}, id="markdown-page"),
    ],
)
async def test_book_export_checks_every_page_in_the_book(
    make_server: MakeServer, library: FileFakeBookStack, fields: dict[str, Any]
) -> None:
    library.add("GET", "/api/pages/20", page(20))
    tag = f"<p>{{{{@{OUTSIDE}}}}}</p>"
    library.add("GET", "/api/pages/21", page(21, raw_html=tag, **fields))
    server = make_server(tools=[export], scope=SCOPE, **FILES)

    message = await error(server, kind="book", id=3, format="html")

    assert message.startswith("Export refused: page 21 may contain a page include")
    [listing] = [r for r in library.requests if r.url.path == "/api/pages"]
    assert listing.url.params["filter[book_id]"] == "3"
    assert exports(library) == []


async def test_too_many_pages_to_check_are_refused_before_reading_them(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    count = SCOPE_CHECK_MAX_READS + 1
    rows = [{"id": 100 + n, "book_id": 3, "chapter_id": 0} for n in range(count)]
    library.add("GET", "/api/pages", {"data": rows, "total": count})
    server = make_server(tools=[export], scope=SCOPE, **FILES)

    message = await error(server, kind="book", id=3, format="html")

    assert message.startswith("Export refused: while this server has a grant")
    assert f"covers more than {SCOPE_CHECK_MAX_READS} pages" in message
    assert not [r for r in library.requests if r.url.path.startswith("/api/pages/")]


# -- pages the lists cannot show ----------------------------------------------------------


async def test_a_listed_page_that_cannot_be_read_is_refused(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    # Hidden from the API user, or deleted, between the list and the read: hidden, it could
    # be shown again while BookStack renders the export.
    library.add("GET", "/api/pages/20", page(20))

    def listed(request: httpx2.Request) -> dict[str, Any]:
        rows = library.list_items(request)
        library.routes.pop(("GET", "/api/pages/20"), None)
        return rows

    library.add("GET", "/api/pages", listed)
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    message = await error(server, kind="book", id=3, format="html")
    assert message.startswith("Export refused: BookStack listed page 20 for this export but did")
    assert message.endswith("Try again.")
    assert exports(library) == []


@pytest.mark.parametrize("fmt", ["html", "plaintext", "pdf"])
async def test_a_page_missing_from_its_own_list_is_refused(
    make_server: MakeServer, library: FileFakeBookStack, fmt: str
) -> None:
    # Read, then hidden from the API user when listed: its content would go unchecked.
    library.add("GET", "/api/pages", {"data": [], "total": 0})
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    message = await error(server, kind="page", id=1, format=fmt)
    assert message.startswith("Export refused: BookStack listed page 1 for this export but did")
    assert exports(library) == []


def heading(name: str, item_id: int) -> str:
    """The heading BookStack's HTML export of a chapter or book puts above a page or chapter."""
    return f'<div class="page-break"></div>\n<h1 id="{name}-{item_id}">{name.title()}</h1>\n'


@pytest.mark.parametrize(
    ("kind", "item_id", "shown"),
    [
        pytest.param("book", 3, [("page", 1), ("page", 20), ("chapter", 5)], id="book"),
        pytest.param("chapter", 5, [("page", 20)], id="chapter"),
    ],
)
async def test_html_export_showing_the_pages_checked_is_returned(
    make_server: MakeServer,
    library: FileFakeBookStack,
    kind: str,
    item_id: int,
    shown: list[tuple[str, int]],
) -> None:
    library.add("GET", "/api/pages/20", page(20, chapter_id=5))
    body = "<html>" + "".join(heading(*item) for item in shown) + "</html>"
    library.add_file(f"/api/{kind}s/{item_id}/export/html", body)
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    result = await call(server, kind=kind, id=item_id, format="html")
    assert result.structured_content["content"] == body


@pytest.mark.parametrize(
    ("kind", "item_id", "shown"),
    [
        # Moved into the book and out again, or hidden from the API user and shown again.
        pytest.param("book", 3, ("page", OUTSIDE), id="book-page"),
        pytest.param("book", 3, ("chapter", 91), id="book-chapter"),
        pytest.param("chapter", 5, ("page", 1), id="chapter-page"),
    ],
)
async def test_html_export_showing_a_page_not_checked_is_refused(
    make_server: MakeServer,
    library: FileFakeBookStack,
    kind: str,
    item_id: int,
    shown: tuple[str, int],
) -> None:
    body = f"<html>{heading(*shown)}<p>{SECRET}</p></html>"
    library.add_file(f"/api/{kind}s/{item_id}/export/html", body)
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    message = await error(server, kind=kind, id=item_id, format="html")
    name, number = shown
    assert message.startswith(f"Export refused: this {kind}'s HTML export shows {name} {number},")
    assert SECRET not in message
    # Without a scope nothing is checked.
    unscoped = make_server(tools=[export], **FILES)
    result = await call(unscoped, kind=kind, id=item_id, format="html")
    assert result.structured_content["content"] == body


# -- images in HTML and PDF exports ---------------------------------------------------------

PHOTO = "/uploads/images/gallery/2026-12/photo.png"
SHOWS_PHOTO = f'<p><img src="https://docs.example.com{PHOTO}"></p>'


def galleries(fake: FileFakeBookStack) -> list[httpx2.Request]:
    return [r for r in fake.requests if r.url.path == "/api/image-gallery"]


@pytest.mark.parametrize("fmt", ["html", "pdf"])
async def test_image_of_the_page_itself_is_allowed(
    make_server: MakeServer, library: FileFakeBookStack, fmt: str
) -> None:
    includer(SHOWS_PHOTO, library)
    library.add_image(PHOTO, uploaded_to=1)
    server = make_server(tools=[export], scope=SCOPE, **FILES)

    await call(server, kind="page", id=1, format=fmt)

    [lookup] = galleries(library)
    assert lookup.url.params["filter[path]"] == PHOTO
    assert exports(library) == [f"/api/pages/1/export/{fmt}"]


async def test_image_of_another_page_inside_the_scope_is_allowed(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    includer(SHOWS_PHOTO, library)
    library.add("GET", "/api/pages/2", page(2))
    library.add_image(PHOTO, uploaded_to=2)
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    await call(server, kind="page", id=1, format="html")
    assert "/api/pages/2" in [r.url.path for r in library.requests]


def owner_moved(fake: FileFakeBookStack) -> None:
    change_page(fake, 2, book_id=9)  # keeping its change time


def owner_deleted(fake: FileFakeBookStack) -> None:
    fake.add("GET", "/api/pages/2", {"error": {"message": "Page not found."}}, 404)


@pytest.mark.parametrize("leave", [owner_moved, owner_deleted], ids=["moved", "deleted"])
@pytest.mark.parametrize(("kind", "item_id"), [("page", 20), ("chapter", 5)])
async def test_a_later_chunk_showing_an_image_of_a_page_that_left_the_scope_fails(
    make_server: MakeServer,
    library: FileFakeBookStack,
    leave: Callable[[FileFakeBookStack], None],
    kind: str,
    item_id: int,
) -> None:
    # The image belongs to page 2: in the book, but not page 20 and not in its chapter, so
    # nothing the export's state holds changes when page 2 leaves the scope.
    library.add("GET", "/api/pages/20", page(20, chapter_id=5, raw_html=SHOWS_PHOTO))
    library.add("GET", "/api/pages/2", page(2))
    library.add_image(PHOTO, uploaded_to=2)
    two_exports(library, f"/{kind}s/{item_id}/export/html")
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    first, second = await chunks(server, 0, 10, kind=kind, id=item_id, format="html")
    assert (first["content"], second["content"]) == (FIRST[:10], FIRST[10:20])
    leave(library)

    message = await error(server, kind=kind, id=item_id, format="html", offset=20, max_chars=10)

    assert message.startswith("Export refused: page 20 shows an image from BookStack's storage")
    assert exports(library) == [f"/api/{kind}s/{item_id}/export/html"]


@pytest.mark.parametrize("fmt", ["html", "pdf"])
@pytest.mark.parametrize(
    "images",
    [
        pytest.param([(PHOTO, OUTSIDE)], id="outside"),
        pytest.param([(PHOTO, MISSING)], id="owner-missing"),
        pytest.param([], id="not-in-the-gallery"),
        pytest.param([(PHOTO.upper(), 1)], id="other-case-only"),
        pytest.param([(PHOTO, 1), (PHOTO.replace("photo", "PHOTO"), OUTSIDE)], id="case-twin"),
    ],
)
async def test_image_not_matched_to_a_page_inside_is_refused(
    make_server: MakeServer,
    library: FileFakeBookStack,
    fmt: str,
    images: list[tuple[str, int]],
) -> None:
    includer(SHOWS_PHOTO, library)
    for path, owner in images:
        library.add_image(path, uploaded_to=owner)
    server = make_server(tools=[export], scope=SCOPE, **FILES)

    message = await error(server, kind="page", id=1, format=fmt)

    assert message.startswith("Export refused: page 1 shows an image from BookStack's storage")
    assert 'Use format "plaintext" or "markdown"' in message
    assert str(OUTSIDE) not in message and SECRET not in message
    assert exports(library) == []


@pytest.mark.parametrize("fmt", ["html", "pdf"])
@pytest.mark.parametrize(
    "src",
    [
        f"{PHOTO}?v=2",
        # dompdf reads these under public/, as uploads/images/gallery/2026-12/photo.png.
        "uploads/./images/gallery/2026-12/photo.png",
        "uploads//images/gallery/2026-12/photo.png",
        "/uploads/./images/gallery/2026-12/photo.png",
        " uploads/./images/gallery/2026-12/photo.png",
        # Fetched over HTTP when BookStack allows untrusted server fetching.
        "https://docs.example.com/uploads/%69mages/gallery/2026-12/photo.png",
    ],
)
async def test_unreadable_image_reference_is_refused_without_a_lookup(
    make_server: MakeServer, library: FileFakeBookStack, fmt: str, src: str
) -> None:
    includer(f'<p><img src="{src}"></p>', library)
    library.add_image(PHOTO, uploaded_to=OUTSIDE)
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    message = await error(server, kind="page", id=1, format=fmt)
    assert message.startswith("Export refused: page 1 shows an image from BookStack's storage")
    assert galleries(library) == []
    assert exports(library) == []


@pytest.mark.parametrize("fmt", ["html", "pdf"])
@pytest.mark.parametrize(
    ("escaped", "looked_up"),
    [
        # dompdf decodes the escape in a `content: url()` and embeds the file.
        pytest.param("upl\\6f ads", True, id="escape"),
        # dompdf decodes escapes twice over; the path is unclear, so nothing is looked up.
        pytest.param("upl\\\\6f ads", False, id="escaped-escape"),
        # dompdf drops an escape past U+10FFFF; other engines replace it.
        pytest.param("upl\\110000 oads", False, id="escape-past-unicode"),
    ],
)
async def test_css_escapes_in_an_image_path_are_read(
    make_server: MakeServer, library: FileFakeBookStack, fmt: str, escaped: str, looked_up: bool
) -> None:
    url = f"{escaped}/images/gallery/2026-12/photo.png"
    includer(f'<style>p::before{{content:url("{url}")}}</style><p>x</p>', library)
    library.add_image(PHOTO, uploaded_to=OUTSIDE)
    server = make_server(tools=[export], scope=SCOPE, **FILES)

    message = await error(server, kind="page", id=1, format=fmt)

    assert message.startswith("Export refused: page 1 shows an image from BookStack's storage")
    assert [r.url.params["filter[path]"] for r in galleries(library)] == [PHOTO] * looked_up
    assert exports(library) == []


async def test_page_checks_run_off_the_event_loop_with_the_request_id(
    make_server: MakeServer,
    library: FileFakeBookStack,
    json_logs: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A large page takes a while to check; the server keeps serving other calls meanwhile.
    includer(SHOWS_PHOTO, library)
    library.add_image(PHOTO, uploaded_to=1)
    threads: list[int] = []

    def spy(check: Callable[[str], Any]) -> Callable[[str], Any]:
        def checked(content: str) -> Any:
            threads.append(threading.get_ident())
            logging.getLogger("bookstack_mcp.tests").info("page check")
            return check(content)

        return checked

    monkeypatch.setattr(export_module, "may_hold_include", spy(export_module.may_hold_include))
    monkeypatch.setattr(export_module, "find_images", spy(export_module.find_images))
    server = make_server(tools=[export], scope=SCOPE, **FILES)

    await call(server, kind="page", id=1, format="html")

    assert threads and threading.get_ident() not in threads
    records = json_logs()
    [tool_call] = [r for r in records if r["msg"] == "tool call"]
    checks = [r for r in records if r["msg"] == "page check"]
    assert len(checks) == len(threads)
    assert {r.get("request_id") for r in checks} == {tool_call["request_id"]}


async def test_plain_text_and_markdown_embed_no_images(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    includer(SHOWS_PHOTO, library)
    library.add_image(PHOTO, uploaded_to=OUTSIDE)
    server = make_server(tools=[export], scope=SCOPE, **FILES)
    await call(server, kind="page", id=1, format="plaintext")
    await call(server, kind="page", id=1, format="markdown")
    assert galleries(library) == []


@pytest.mark.parametrize(
    ("kind", "item_id", "described", "where"),
    [
        ("chapter", 5, "/api/chapters/5", "chapter 5"),
        ("book", 3, "/api/books/3", "book 3"),
        ("book", 3, "/api/chapters/5", "chapter 5"),
    ],
)
async def test_images_in_descriptions_are_checked(
    make_server: MakeServer,
    library: FileFakeBookStack,
    kind: str,
    item_id: int,
    described: str,
    where: str,
) -> None:
    _status, body = library.routes[("GET", described)]
    library.add("GET", described, {**body, "description_html": SHOWS_PHOTO})
    library.add_image(PHOTO, uploaded_to=OUTSIDE)
    server = make_server(tools=[export], scope=SCOPE, **FILES)

    message = await error(server, kind=kind, id=item_id, format="html")

    assert message.startswith(f"Export refused: {where} shows an image from BookStack's storage")
    assert exports(library) == []


async def test_description_changed_during_the_export_throws_it_away(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    def change() -> None:
        later = {"description_html": SHOWS_PHOTO, "updated_at": "2026-12-01T10:00:01.000000Z"}
        _status, body = library.routes[("GET", "/api/chapters/5")]
        library.add("GET", "/api/chapters/5", {**body, **later})

    edit_during_export(library, "/api/books/3/export/html", change)
    server = make_server(tools=[export], scope=SCOPE, **FILES)

    message = await error(server, kind="book", id=3, format="html")

    assert message.startswith("Export refused: pages in this book changed while BookStack made")
    relisted = [r.url.params for r in library.requests if r.url.path == "/api/chapters"]
    assert [p.get("filter[book_id]") for p in relisted] == ["3", "3"]


# -- slow exports ---------------------------------------------------------------------------


@pytest.mark.parametrize("answer", ["timeout", "504"])
async def test_slow_export_is_requested_once(
    make_server: MakeServer, library: FileFakeBookStack, answer: str
) -> None:
    def slow(request: httpx2.Request) -> bytes:
        if answer == "timeout":
            raise httpx2.ReadTimeout("slow", request=request)
        return b""

    if answer == "timeout":
        library.add_file("/api/pages/1/export/pdf", slow)
    else:
        library.files.pop(("GET", "/api/pages/1/export/pdf"))
        library.add("GET", "/api/pages/1/export/pdf", {"error": {"message": "Gateway"}}, 504)
    server = make_server(tools=[export], **FILES)

    message = await error(server, kind="page", id=1, format="pdf")

    assert "BookStack took too long to make this export, so it was not asked again" in message
    assert [r.url.path for r in library.requests].count("/api/pages/1/export/pdf") == 1


# -- a grant hiding pages or chapters inside --------------------------------------------------


def grant_scope(client: BookStackClient, *entries: tuple[str, int, str]) -> Scope:
    return Scope(
        [
            GrantEntry.model_validate({"kind": kind, "id": item_id, "rights": set(rights)})
            for kind, item_id, rights in entries
        ],
        client,
    )


@pytest.fixture
def hiding(library: FileFakeBookStack) -> FileFakeBookStack:
    """`library` with page 42 in book 3, page 43 in chapter 5 and the empty chapter 6."""
    library.add(
        "GET",
        "/api/chapters/6",
        {"id": 6, "book_id": 3, "name": "Empty", "slug": "empty", "book_slug": "manual", **ABOUT},
    )
    library.add("GET", "/api/pages/42", page(42, name="Salaries", slug="salaries"))
    library.add("GET", "/api/pages/43", page(43, chapter_id=5))
    return library


@pytest.mark.parametrize(
    ("kind", "item_id", "entries", "hidden"),
    [
        pytest.param("book", 3, [("page", 42, "")], "page 42", id="book-page"),
        pytest.param("book", 3, [("chapter", 6, "")], "chapter 6", id="book-chapter"),
        pytest.param("chapter", 5, [("page", 43, "")], "page 43", id="chapter-page"),
        pytest.param("chapter", 5, [("chapter", 5, "r"), ("page", 43, "")], "page 43", id="own"),
    ],
)
async def test_export_holding_a_page_or_chapter_the_grant_hides_is_refused(
    make_server: MakeServer,
    hiding: FileFakeBookStack,
    bookstack_client: BookStackClient,
    kind: str,
    item_id: int,
    entries: list[tuple[str, int, str]],
    hidden: str,
) -> None:
    scope = grant_scope(bookstack_client, ("book", 3, "r"), *entries)
    server = make_server(tools=[export], scope=scope, **FILES)
    message = await error(server, kind=kind, id=item_id, format="html")
    assert message.startswith(
        f"{kind.capitalize()} {item_id} cannot be exported: it holds an item the "
        "server's grant hides"
    )
    assert hidden.split()[1] not in message.replace(f"{kind.capitalize()} {item_id}", "")
    assert "one by one" in message
    assert exports(hiding) == []


async def test_export_without_hidden_items_goes_through_under_item_entries(
    make_server: MakeServer, hiding: FileFakeBookStack, bookstack_client: BookStackClient
) -> None:
    scope = grant_scope(bookstack_client, ("book", 3, "r"), ("page", 9999, ""))
    server = make_server(tools=[export], scope=scope, **FILES)
    result = await call(server, kind="book", id=3, format="html")
    assert result.structured_content["content"] == "html of /api/books/3"


async def test_chapters_the_export_trusts_are_the_ones_checked_against_the_grant(
    make_server: MakeServer, hiding: FileFakeBookStack, bookstack_client: BookStackClient
) -> None:
    """A hidden chapter moved into the book after the first chapter list must not be trusted."""
    answers = 0

    def chapters(request: httpx2.Request) -> dict[str, Any]:
        nonlocal answers
        answers += 1
        rows = hiding.list_items(request)
        if answers == 1:
            rows["data"] = [row for row in rows["data"] if row["id"] != 6]
            rows["total"] = len(rows["data"])
        return rows

    hiding.add("GET", "/api/chapters", chapters)
    scope = grant_scope(bookstack_client, ("book", 3, "r"), ("chapter", 6, ""))
    server = make_server(tools=[export], scope=scope, **FILES)
    message = await error(server, kind="book", id=3, format="html")
    assert "chapter" in message or "changed" in message


async def test_chapters_of_a_book_are_listed_once_before_and_once_after_the_export(
    make_server: MakeServer, hiding: FileFakeBookStack, bookstack_client: BookStackClient
) -> None:
    scope = grant_scope(bookstack_client, ("book", 3, "r"), ("page", 9999, ""))
    server = make_server(tools=[export], scope=scope, **FILES)
    await call(server, kind="book", id=3, format="html")
    listed = [r for r in hiding.requests if r.url.path == "/api/chapters" and r.method == "GET"]
    assert len(listed) == 2


async def test_chapter_export_leaves_the_slug_of_a_book_the_grant_hides_out(
    make_server: MakeServer, library: FileFakeBookStack
) -> None:
    server = make_server(tools=[export], grant="chapter:5=r", **FILES)
    result = await call(server, kind="chapter", id=5, format="html")
    assert not result.is_error, result.content
    out = result.structured_content
    assert out["url"] == ""
    assert "manual" not in json.dumps(out)
