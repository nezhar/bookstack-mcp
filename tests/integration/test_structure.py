"""create_book, create_chapter and update_item against a real BookStack, through MCP.

Covers creating books and chapters, moving a chapter, renaming and retagging, a shelf's book
list, the viewer's permission error, the hidden `structure` toolset and BOOKSTACK_MCP_SCOPE.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx2
import pytest
from fastmcp import Client

from bookstack_mcp.client import BookStackClient
from bookstack_mcp.config import Settings
from bookstack_mcp.server import build_server
from bookstack_mcp.tools import discover_tools
from bookstack_mcp.tools.create_page import NAME_MAX_CHARS

from .conftest import VIEWER_ROLE, BookStackInstance, Credentials, _expect, api

pytestmark = pytest.mark.integration

STRUCTURE_TOOLS = {"create_book", "create_chapter", "update_item"}
MISSING = 999_999_999


@asynccontextmanager
async def _mcp(
    bookstack: BookStackInstance,
    credentials: Credentials | None = None,
    *,
    toolsets: str | None = "structure",
    scope: str | None = None,
) -> AsyncIterator[Client[Any]]:
    """A server with every tool, the `structure` toolset (`None`: the default toolsets) and
    `scope`."""
    creds = credentials or bookstack.admin
    async with BookStackClient(bookstack.base_url, creds.token_id, creds.token_secret) as client:
        settings = Settings(
            url=bookstack.base_url,
            token_id=creds.token_id,
            token_secret=creds.token_secret,
            scope=scope,
            _env_file=None,
            **({} if toolsets is None else {"toolsets": toolsets}),
        )
        server = build_server(settings, client, await client.system(), tools=discover_tools())
        async with Client(server) as mcp:
            yield mcp


async def call(mcp: Client[Any], tool: str, **args: Any) -> dict[str, Any]:
    result = await mcp.call_tool(tool, args, raise_on_error=False)
    assert not result.is_error, result.content
    assert result.structured_content is not None
    return dict(result.structured_content)


async def error(mcp: Client[Any], tool: str, **args: Any) -> str:
    result = await mcp.call_tool(tool, args, raise_on_error=False)
    assert result.is_error, f"{tool} succeeded"
    return str(result.content[0].text)  # type: ignore[union-attr]


def get(admin: httpx2.Client, path: str) -> dict[str, Any]:
    item: dict[str, Any] = _expect(api(admin, "GET", path), 200)
    return item


def create(admin: httpx2.Client, path: str, **body: Any) -> int:
    return int(_expect(api(admin, "POST", path, json=body), 200)["id"])


def tags_of(item: dict[str, Any]) -> list[tuple[str, str]]:
    return sorted((t["name"], t["value"]) for t in item["tags"])


def shelf_books(admin: httpx2.Client, shelf_id: int) -> list[int]:
    return [b["id"] for b in get(admin, f"/shelves/{shelf_id}")["books"]]


@pytest.fixture
def cleanup(admin_client: httpx2.Client) -> Iterator[Callable[[str, int], None]]:
    """`cleanup("books", id)` deletes the item after the test; shelves go first."""
    items: list[tuple[str, int]] = []
    yield lambda kind, item_id: items.append((kind, item_id))
    for kind, item_id in sorted(items, key=lambda i: i[0] != "shelves"):
        api(admin_client, "DELETE", f"/{kind}/{item_id}")


def new_book(admin: httpx2.Client, cleanup: Callable[[str, int], None], label: str) -> int:
    book_id = create(admin, "/books", name=f"it-{label}-{uuid.uuid4().hex[:8]}")
    cleanup("books", book_id)
    return book_id


# -- visibility and permissions --------------------------------------------------------


async def test_structure_toolset_is_hidden_by_default(bookstack: BookStackInstance) -> None:
    async with _mcp(bookstack, toolsets=None) as mcp:
        default = {t.name for t in await mcp.list_tools()}
    async with _mcp(bookstack, toolsets="core,structure") as mcp:
        enabled = {t.name for t in await mcp.list_tools()}
    assert default and not default & STRUCTURE_TOOLS
    assert enabled >= STRUCTURE_TOOLS | default


async def test_viewer_gets_a_permission_error(
    bookstack: BookStackInstance,
    admin_client: httpx2.Client,
    sandbox_book: int,
    cleanup: Callable[[str, int], None],
) -> None:
    shelf = create(admin_client, "/shelves", name="it-viewer-shelf", books=[sandbox_book])
    cleanup("shelves", shelf)
    chapter = create(admin_client, "/chapters", book_id=sandbox_book, name="Viewer chapter")
    async with _mcp(bookstack, bookstack.viewer) as mcp:
        messages = [
            await error(mcp, "create_book", name="it-viewer-must-not-create"),
            await error(mcp, "create_chapter", book_id=sandbox_book, name="Nope"),
            await error(mcp, "update_item", kind="book", id=sandbox_book, name="Nope"),
            await error(mcp, "update_item", kind="chapter", id=chapter, name="Nope"),
            await error(mcp, "update_item", kind="shelf", id=shelf, name="Nope"),
        ]
    for message in messages:
        assert message.startswith("BookStack error (HTTP 403): ")
    assert get(admin_client, f"/books/{sandbox_book}")["contents"][0]["name"] == "Viewer chapter"
    assert get(admin_client, f"/shelves/{shelf}")["name"] == "it-viewer-shelf"


# -- create_book and create_chapter ----------------------------------------------------


async def test_create_book_on_a_shelf(
    bookstack: BookStackInstance,
    admin_client: httpx2.Client,
    cleanup: Callable[[str, int], None],
) -> None:
    existing = new_book(admin_client, cleanup, "on-shelf")
    shelf = create(
        admin_client, "/shelves", name=f"it-shelf-{uuid.uuid4().hex[:8]}", books=[existing]
    )
    cleanup("shelves", shelf)
    async with _mcp(bookstack) as mcp:
        book = await call(
            mcp, "create_book", name=f"it-shelved-{uuid.uuid4().hex[:8]}", shelf_id=shelf
        )
    cleanup("books", book["book_id"])
    assert book["shelf_id"] == shelf
    assert book["notes"] == []
    assert sorted(shelf_books(admin_client, shelf)) == sorted([existing, book["book_id"]])


async def test_create_book_and_chapter(
    bookstack: BookStackInstance,
    admin_client: httpx2.Client,
    cleanup: Callable[[str, int], None],
) -> None:
    name = f"it-created-{uuid.uuid4().hex[:8]}"
    async with _mcp(bookstack) as mcp:
        book = await call(
            mcp,
            "create_book",
            name=name,
            description="Line one.\nLine two.",
            tags=[{"name": "team", "value": "ops"}, {"name": "draft"}],
        )
        cleanup("books", book["book_id"])
        chapter = await call(
            mcp,
            "create_chapter",
            book_id=book["book_id"],
            name="Setup",
            description="First steps.",
            tags=[{"name": "level", "value": "1"}],
            priority=7,
        )

    stored = get(admin_client, f"/books/{book['book_id']}")
    assert (stored["name"], stored["description"]) == (name, "Line one.\nLine two.")
    assert tags_of(stored) == [("draft", ""), ("team", "ops")]
    assert book == {
        "book_id": stored["id"],
        "name": name,
        "url": f"{bookstack.base_url}/books/{stored['slug']}",
        "shelf_id": None,
        "notes": [],
    }
    stored_chapter = get(admin_client, f"/chapters/{chapter['chapter_id']}")
    assert stored_chapter["book_id"] == book["book_id"]
    assert (stored_chapter["name"], stored_chapter["description"]) == ("Setup", "First steps.")
    assert stored_chapter["priority"] == 7
    assert tags_of(stored_chapter) == [("level", "1")]
    assert chapter["url"] == (
        f"{bookstack.base_url}/books/{stored['slug']}/chapter/{stored_chapter['slug']}"
    )
    assert (chapter["book_id"], chapter["notes"]) == (book["book_id"], [])


async def test_default_template(
    bookstack: BookStackInstance,
    admin_client: httpx2.Client,
    sandbox_book: int,
    cleanup: Callable[[str, int], None],
    tinker: Callable[[str], str],
) -> None:
    page = create(admin_client, "/pages", book_id=sandbox_book, name="Template", markdown="x")
    async with _mcp(bookstack) as mcp:
        plain = await call(
            mcp, "create_chapter", book_id=sandbox_book, name="Ch", default_template_id=page
        )
        output = tinker(
            f"$p = \\BookStack\\Entities\\Models\\Page::query()->findOrFail({page}); "
            '$p->template = true; $p->save(); echo "TEMPLATE_OK";'
        )
        assert "TEMPLATE_OK" in output, output
        book = await call(
            mcp, "create_book", name=f"it-template-{uuid.uuid4().hex[:8]}", default_template_id=page
        )
        cleanup("books", book["book_id"])
        chapter = await call(
            mcp, "create_chapter", book_id=sandbox_book, name="Ch2", default_template_id=page
        )

    [note] = plain["notes"]
    assert note.startswith(f"Page {page} is not a template page the API user can see")
    assert get(admin_client, f"/chapters/{plain['chapter_id']}")["default_template_id"] is None
    assert (book["notes"], chapter["notes"]) == ([], [])
    assert get(admin_client, f"/books/{book['book_id']}")["default_template_id"] == page
    assert get(admin_client, f"/chapters/{chapter['chapter_id']}")["default_template_id"] == page


async def test_blank_name_returns_bookstack_field_error(
    bookstack: BookStackInstance, sandbox_book: int
) -> None:
    async with _mcp(bookstack) as mcp:
        book = await error(mcp, "create_book", name="   ")
        chapter = await error(mcp, "create_chapter", book_id=sandbox_book, name="   ")
    assert "Field errors: name:" in book
    assert "Field errors: name:" in chapter


def test_bookstack_cuts_long_book_chapter_and_shelf_names(
    admin_client: httpx2.Client, sandbox_book: int, cleanup: Callable[[str, int], None]
) -> None:
    # Why the tools refuse names over 191 characters: BookStack accepts up to 255 and stores
    # the first 191, without an error, on create and on update.
    chapter = create(admin_client, "/chapters", book_id=sandbox_book, name="c" * 200)
    shelf = create(admin_client, "/shelves", name="s" * 200)
    cleanup("shelves", shelf)
    assert get(admin_client, f"/chapters/{chapter}")["name"] == "c" * NAME_MAX_CHARS
    assert get(admin_client, f"/shelves/{shelf}")["name"] == "s" * NAME_MAX_CHARS
    _expect(api(admin_client, "PUT", f"/books/{sandbox_book}", json={"name": "b" * 255}), 200)
    assert get(admin_client, f"/books/{sandbox_book}")["name"] == "b" * NAME_MAX_CHARS


async def test_blank_names_are_refused_on_update(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    name = get(admin_client, f"/books/{sandbox_book}")["name"]
    # Why: BookStack trims the name of an update and stores an empty one.
    _expect(api(admin_client, "PUT", f"/books/{sandbox_book}", json={"name": " \u200b "}), 200)
    assert get(admin_client, f"/books/{sandbox_book}")["name"] == ""
    _expect(api(admin_client, "PUT", f"/books/{sandbox_book}", json={"name": name}), 200)

    async with _mcp(bookstack) as mcp:
        message = await error(mcp, "update_item", kind="book", id=sandbox_book, name="\u200b ")

    assert "name must not be blank" in message
    assert get(admin_client, f"/books/{sandbox_book}")["name"] == name


async def test_names_are_limited_to_what_bookstack_keeps(
    bookstack: BookStackInstance,
    admin_client: httpx2.Client,
    sandbox_book: int,
    cleanup: Callable[[str, int], None],
) -> None:
    longest = "n" * (NAME_MAX_CHARS - 9) + uuid.uuid4().hex[:9]
    padded = "\u3000 " + longest + "\u200b"  # BookStack trims both ends first
    async with _mcp(bookstack) as mcp:
        book = await call(mcp, "create_book", name=padded)
        cleanup("books", book["book_id"])
        chapter = await call(mcp, "create_chapter", book_id=sandbox_book, name=padded)
        renamed = await call(mcp, "update_item", kind="book", id=sandbox_book, name=padded)
        too_long = [
            await error(mcp, "create_book", name=longest + "x"),
            await error(mcp, "create_chapter", book_id=sandbox_book, name=longest + "x"),
            await error(
                mcp, "update_item", kind="chapter", id=chapter["chapter_id"], name=longest + "x"
            ),
        ]
    assert get(admin_client, f"/books/{book['book_id']}")["name"] == book["name"] == longest
    assert get(admin_client, f"/chapters/{chapter['chapter_id']}")["name"] == longest
    assert get(admin_client, f"/books/{sandbox_book}")["name"] == longest
    assert renamed["verified"] is True
    assert all(f"only the first {NAME_MAX_CHARS}" in message for message in too_long)
    assert get(admin_client, f"/chapters/{chapter['chapter_id']}")["name"] == longest


# -- update_item -----------------------------------------------------------------------


async def test_update_book_name_description_and_tags(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    _expect(
        api(
            admin_client,
            "PUT",
            f"/books/{sandbox_book}",
            json={
                "description_html": "<p><strong>Bold</strong> start</p>",
                "tags": [{"name": "old", "value": "1"}, {"name": "keep", "value": "x"}],
            },
        ),
        200,
    )
    name = f"it-renamed-{uuid.uuid4().hex[:8]}"
    tags = [{"name": "keep", "value": "x"}, {"name": "new", "value": ""}]
    async with _mcp(bookstack) as mcp:
        out = await call(
            mcp,
            "update_item",
            kind="book",
            id=sandbox_book,
            name=name,
            description="Plain now.",
            tags=tags,
        )
        cleared = await call(mcp, "update_item", kind="book", id=sandbox_book, tags=[])

    stored = get(admin_client, f"/books/{sandbox_book}")
    assert stored["name"] == name
    assert stored["description"] == "Plain now."
    assert "<strong>" not in stored["description_html"]
    assert (out["verified"], out["changed"]) == (True, ["name", "description", "tags"])
    assert sorted((t["name"], t["value"]) for t in out["tags"]) == [("keep", "x"), ("new", "")]
    assert out["url"] == f"{bookstack.base_url}/books/{stored['slug']}"
    assert (cleared["tags"], cleared["verified"]) == ([], True)
    assert stored["tags"] == []


async def test_move_chapter_with_its_pages(
    bookstack: BookStackInstance,
    admin_client: httpx2.Client,
    sandbox_book: int,
    cleanup: Callable[[str, int], None],
) -> None:
    target = new_book(admin_client, cleanup, "target")
    chapter = create(admin_client, "/chapters", book_id=sandbox_book, name="Moving chapter")
    page = create(admin_client, "/pages", chapter_id=chapter, name="Inside", markdown="Body.")
    async with _mcp(bookstack) as mcp:
        missing = await error(mcp, "update_item", kind="chapter", id=chapter, book_id=MISSING)
        out = await call(
            mcp,
            "update_item",
            kind="chapter",
            id=chapter,
            book_id=target,
            name="Moved chapter",
            tags=[{"name": "moved", "value": "yes"}],
        )

    assert missing.startswith(f"Book {MISSING} was not found, or the API user cannot see it")
    stored = get(admin_client, f"/chapters/{chapter}")
    assert (stored["book_id"], stored["name"]) == (target, "Moved chapter")
    assert tags_of(stored) == [("moved", "yes")]
    assert get(admin_client, f"/pages/{page}")["book_id"] == target
    assert (out["book_id"], out["verified"]) == (target, True)
    assert out["changed"] == ["name", "tags", "book_id"]
    target_slug = get(admin_client, f"/books/{target}")["slug"]
    assert out["url"] == f"{bookstack.base_url}/books/{target_slug}/chapter/{stored['slug']}"


async def test_shelf_rename_and_books(
    bookstack: BookStackInstance,
    admin_client: httpx2.Client,
    cleanup: Callable[[str, int], None],
) -> None:
    one, two, three, four, five = (new_book(admin_client, cleanup, f"s{n}") for n in range(5))
    shelf = create(admin_client, "/shelves", name="it-shelf", books=[one, two, three])
    cleanup("shelves", shelf)
    async with _mcp(bookstack) as mcp:
        renamed = await call(
            mcp,
            "update_item",
            kind="shelf",
            id=shelf,
            name="it-shelf-renamed",
            tags=[{"name": "area", "value": "ops"}],
        )
        added = await call(mcp, "update_item", kind="shelf", id=shelf, add_books=[five, four])
        after_add = shelf_books(admin_client, shelf)
        removed = await call(mcp, "update_item", kind="shelf", id=shelf, remove_books=[two])
        after_remove = shelf_books(admin_client, shelf)
        both = await call(
            mcp, "update_item", kind="shelf", id=shelf, add_books=[two], remove_books=[one, five]
        )
        after_both = shelf_books(admin_client, shelf)
        unknown = await call(mcp, "update_item", kind="shelf", id=shelf, add_books=[MISSING])
        replaced = await call(mcp, "update_item", kind="shelf", id=shelf, books=[four, one])
        after_replace = shelf_books(admin_client, shelf)
        emptied = await call(mcp, "update_item", kind="shelf", id=shelf, books=[])

    stored = get(admin_client, f"/shelves/{shelf}")
    assert stored["name"] == "it-shelf-renamed"
    assert tags_of(stored) == [("area", "ops")]
    assert (renamed["verified"], renamed["changed"]) == (True, ["name", "tags"])
    assert [b["id"] for b in renamed["books"]] == [one, two, three]
    assert renamed["url"] == f"{bookstack.base_url}/shelves/{stored['slug']}"

    assert after_add == [one, two, three, five, four]
    assert [b["id"] for b in added["books"]] == after_add
    assert after_remove == [one, three, five, four]
    assert after_both == [three, four, two]
    assert after_replace == [four, one]
    for out in (added, removed, both, replaced, emptied):
        assert out["verified"] is True, out
    assert unknown["verified"] is False
    assert unknown["notes"][0].startswith(f"books: {MISSING} are not on the shelf.")
    assert emptied["books"] == []
    assert shelf_books(admin_client, shelf) == []


async def test_books_keep_the_books_the_api_user_cannot_see(
    bookstack: BookStackInstance,
    admin_client: httpx2.Client,
    cleanup: Callable[[str, int], None],
) -> None:
    seen, hidden, other = (new_book(admin_client, cleanup, n) for n in ("seen", "hidden", "other"))
    shelf = create(admin_client, "/shelves", name="it-hidden", books=[seen, hidden])
    cleanup("shelves", shelf)
    roles = _expect(
        api(admin_client, "GET", "/roles", params={"filter[display_name]": VIEWER_ROLE}), 200
    )
    role_id = roles["data"][0]["id"]

    def viewer_may(view: bool, update: bool) -> dict[str, Any]:
        flags = {"view": view, "create": False, "update": update, "delete": False}
        return {"role_permissions": [{"role_id": role_id, **flags}]}

    # The viewer cannot see `hidden`, and may change this one shelf.
    for path, body in (
        (f"/content-permissions/book/{hidden}", viewer_may(False, False)),
        (f"/content-permissions/bookshelf/{shelf}", viewer_may(True, True)),
    ):
        _expect(api(admin_client, "PUT", path, json=body), 200)
    async with _mcp(bookstack, bookstack.viewer) as mcp:
        out = await call(mcp, "update_item", kind="shelf", id=shelf, books=[other])

    assert [b["id"] for b in out["books"]] == [other]
    assert out["verified"] is True
    assert shelf_books(admin_client, shelf) == [other, hidden]


# -- the scope -------------------------------------------------------------------------


@dataclass(frozen=True)
class Scoped:
    write_book: int
    read_book: int
    outside_book: int
    on_shelf: int
    pinned: int
    write_shelf: int
    read_shelf: int
    outside_shelf: int
    write_chapter: int
    read_chapter: int

    @property
    def scope(self) -> str:
        """`pinned` is on the write shelf but `read` through its own entry."""
        return (
            f"book:{self.write_book}=write,book:{self.read_book}=read,"
            f"shelf:{self.write_shelf}=write,shelf:{self.read_shelf}=read,book:{self.pinned}=read"
        )


@pytest.fixture
def scoped(admin_client: httpx2.Client, cleanup: Callable[[str, int], None]) -> Scoped:
    books = {
        label: new_book(admin_client, cleanup, label)
        for label in ("write", "read", "outside", "on-shelf", "pinned", "on-read-shelf")
    }
    shelves = {
        "write": create(
            admin_client, "/shelves", name="it-w", books=[books["on-shelf"], books["pinned"]]
        ),
        "read": create(admin_client, "/shelves", name="it-r", books=[books["on-read-shelf"]]),
        "outside": create(admin_client, "/shelves", name="it-o", books=[books["outside"]]),
    }
    for shelf_id in shelves.values():
        cleanup("shelves", shelf_id)
    return Scoped(
        write_book=books["write"],
        read_book=books["read"],
        outside_book=books["outside"],
        on_shelf=books["on-shelf"],
        pinned=books["pinned"],
        write_shelf=shelves["write"],
        read_shelf=shelves["read"],
        outside_shelf=shelves["outside"],
        write_chapter=create(admin_client, "/chapters", book_id=books["write"], name="W"),
        read_chapter=create(admin_client, "/chapters", book_id=books["read"], name="R"),
    )


async def test_scope_refuses_writes_it_does_not_allow(
    bookstack: BookStackInstance, admin_client: httpx2.Client, scoped: Scoped
) -> None:
    name = f"it-scoped-{uuid.uuid4().hex[:8]}"
    shelf = scoped.write_shelf
    async with _mcp(bookstack, scope=scoped.scope) as mcp:
        listed = {t.name for t in await mcp.list_tools()}
        create_book = await error(mcp, "create_book", name=name)
        book_outside = await error(mcp, "create_book", name=name, shelf_id=scoped.outside_shelf)
        refused = {
            "book on read shelf": await error(
                mcp, "create_book", name=name, shelf_id=scoped.read_shelf
            ),
            "chapter in read book": await error(
                mcp, "create_chapter", book_id=scoped.read_book, name="x"
            ),
            "read book": await error(
                mcp, "update_item", kind="book", id=scoped.read_book, name="x"
            ),
            "pinned book": await error(mcp, "update_item", kind="book", id=scoped.pinned, name="x"),
            "read chapter": await error(
                mcp, "update_item", kind="chapter", id=scoped.read_chapter, name="x"
            ),
            "move to read": await error(
                mcp,
                "update_item",
                kind="chapter",
                id=scoped.write_chapter,
                book_id=scoped.read_book,
            ),
            "read shelf": await error(
                mcp, "update_item", kind="shelf", id=scoped.read_shelf, name="x"
            ),
            "add read": await error(
                mcp, "update_item", kind="shelf", id=shelf, add_books=[scoped.read_book]
            ),
            "remove pinned": await error(
                mcp, "update_item", kind="shelf", id=shelf, remove_books=[scoped.pinned]
            ),
            "replace without pinned": await error(
                mcp, "update_item", kind="shelf", id=shelf, books=[scoped.on_shelf]
            ),
        }
        outside = {
            "chapter outside": await error(
                mcp, "create_chapter", book_id=scoped.outside_book, name="x"
            ),
            "book outside": await error(
                mcp, "update_item", kind="book", id=scoped.outside_book, name="x"
            ),
            "move outside": await error(
                mcp,
                "update_item",
                kind="chapter",
                id=scoped.write_chapter,
                book_id=scoped.outside_book,
            ),
            "shelf outside": await error(
                mcp, "update_item", kind="shelf", id=scoped.outside_shelf, name="x"
            ),
            "add outside": await error(
                mcp, "update_item", kind="shelf", id=shelf, add_books=[scoped.outside_book]
            ),
        }

    # create_book is listed while an entry allows c or u, and needs a shelf with c.
    assert {"create_book", "create_chapter", "update_item"} <= listed
    assert create_book.startswith("Give shelf_id")
    assert book_outside.startswith("BookStack error (HTTP 404): Shelf not found.")
    found = _expect(api(admin_client, "GET", "/books", params={"filter[name]": name}), 200)
    assert found["data"] == []
    creating = {"book on read shelf", "chapter in read book", "move to read"}
    for what, message in refused.items():
        if what in creating:
            assert " does not allow create on this server" in message, what
            assert "Nothing was created" in message, what
        else:
            assert " does not allow update on this server" in message, what
            assert "Nothing was written" in message, what
    for what, message in outside.items():
        assert " is not in this server's grant" in message, what
        if what in {"chapter outside", "move outside"}:
            assert " cannot create there. Nothing was created" in message, what
        elif what == "shelf outside":
            assert " cannot update it. Nothing was written" in message, what
        else:
            assert " cannot update there. Nothing was written" in message, what
    assert get(admin_client, f"/chapters/{scoped.read_chapter}")["name"] == "R"
    for book_id in (scoped.read_book, scoped.pinned, scoped.outside_book):
        assert get(admin_client, f"/books/{book_id}")["name"].startswith("it-")
    assert get(admin_client, f"/chapters/{scoped.write_chapter}")["book_id"] == scoped.write_book
    assert shelf_books(admin_client, shelf) == [scoped.on_shelf, scoped.pinned]
    assert get(admin_client, f"/shelves/{scoped.read_shelf}")["name"] == "it-r"


async def test_scope_allows_writes_and_follows_the_shelf(
    bookstack: BookStackInstance, admin_client: httpx2.Client, scoped: Scoped
) -> None:
    shelf = scoped.write_shelf
    async with _mcp(bookstack, scope=scoped.scope) as mcp:
        chapter = await call(mcp, "create_chapter", book_id=scoped.write_book, name="New")
        renamed = await call(mcp, "update_item", kind="book", id=scoped.on_shelf, name="On it")
        moved = await call(
            mcp, "update_item", kind="chapter", id=scoped.write_chapter, book_id=scoped.on_shelf
        )
        shelf_out = await call(
            mcp,
            "update_item",
            kind="shelf",
            id=shelf,
            name="it-w-renamed",
            add_books=[scoped.write_book],
            remove_books=[scoped.on_shelf],
        )
        # on_shelf left the shelf: it is outside the scope at once, not after a refresh.
        gone = await error(mcp, "update_item", kind="book", id=scoped.on_shelf, name="Gone")
        still = await call(mcp, "update_item", kind="book", id=scoped.write_book, name="Still")

    assert chapter["book_id"] == scoped.write_book
    assert (renamed["verified"], moved["book_id"]) == (True, scoped.on_shelf)
    assert shelf_books(admin_client, shelf) == [scoped.pinned, scoped.write_book]
    assert [b["id"] for b in shelf_out["books"]] == [scoped.pinned, scoped.write_book]
    assert shelf_out["verified"] is True
    assert gone.startswith(f"Book {scoped.on_shelf} is not in this server's grant")
    assert get(admin_client, f"/books/{scoped.on_shelf}")["name"] == "On it"
    assert still["verified"] is True
