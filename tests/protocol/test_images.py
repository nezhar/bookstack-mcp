"""The image tools through MCP: visibility, error mapping, image content and scope refusals.

BookStack is faked here; what BookStack stores and returns is proven in
tests/integration/test_images.py.
"""

from __future__ import annotations

import base64
from email.message import Message
from email.parser import BytesParser
from typing import Any

import httpx2
import mcp_types
import pytest
from fastmcp import Client

from bookstack_mcp.tools import discover_tools
from bookstack_mcp.tools.images import (
    ImageDetails,
    list_images,
    read_image,
    update_image,
    upload_image,
)

from .conftest import BASE_URL, FakeBookStack, MakeServer, form_fields

TOOLS = [list_images, read_image, upload_image, update_image]
NAMES = {"list_images", "read_image", "upload_image", "update_image"}
WRITE = {"upload_image", "update_image"}
MISSING_IMAGE = "BookStack error (HTTP 404): The requested resource could not be found."
MISSING_PAGE = {"error": {"code": 404, "message": "Page not found."}}
SECRET = "Org chart with salaries"  # noqa: S105 - an image name that must not leak
PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + bytes(17)
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + bytes(8)
AVIF = b"\x00\x00\x00\x1cftypavif" + bytes(8)
SCOPE = "book:1=read,book:2=write"


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def image(image_id: int, page_id: int, name: str = "", extension: str = "png") -> dict[str, Any]:
    name = name or f"Image {image_id}"
    path = f"/uploads/images/gallery/2026-12/img-{image_id}.{extension}"
    url = BASE_URL + path
    display = f"{BASE_URL}/uploads/images/gallery/2026-12/scaled-1680-/img-{image_id}.{extension}"
    return {
        "id": image_id,
        "name": name,
        "url": url,
        "path": path,
        "type": "gallery",
        "uploaded_to": page_id,
        "created_at": "2026-12-01T10:00:00.000000Z",
        "updated_at": "2026-12-02T10:00:00.000000Z",
        "thumbs": {"gallery": f"{BASE_URL}/thumbs/{image_id}", "display": display},
        "content": {
            "html": f'<a href="{url}" target="_blank"><img src="{display}" alt="{name}"></a>',
            "markdown": f"![{name}]({display})",
        },
    }


class Gallery(FakeBookStack):
    """Pages 10, 20 and 90 in books 1, 2 and 9, page 99 missing; images 11 (page 10), 21
    (page 20), 91 (page 90, named `SECRET`) and 98 (on the missing page 99). The gallery list
    answers `filter[id]` and `filter[uploaded_to]`; `data` holds each image's file, `details`
    details that differ from the list."""

    def __init__(self) -> None:
        super().__init__()
        self.images = {
            11: image(11, 10),
            21: image(21, 20),
            91: image(91, 90, name=SECRET),
            98: image(98, 99),
        }
        self.data: dict[int, bytes] = {11: PNG, 21: PNG, 91: PNG, 98: PNG}
        self.details: dict[int, dict[str, Any]] = {}
        """Details that differ from the list row, by image id."""
        pages = {10: 1, 20: 2, 90: 9}
        for page_id, book_id in pages.items():
            self.add("GET", f"/api/pages/{page_id}", {"id": page_id, "book_id": book_id})
        self.add("GET", "/api/pages/99", MISSING_PAGE, status=404)
        rows = [{"id": p, "book_id": b} for p, b in pages.items()]
        self.add("GET", "/api/pages", {"data": rows, "total": len(rows)})
        self.add("GET", "/api/image-gallery", self.listing)

    def listing(self, request: httpx2.Request) -> dict[str, Any]:
        params = request.url.params
        rows = [
            {k: v for k, v in row.items() if k not in ("thumbs", "content")}
            for row in sorted(self.images.values(), key=lambda row: -row["id"])
            if params.get("filter[id]", str(row["id"])) == str(row["id"])
            and params.get("filter[uploaded_to]", str(row["uploaded_to"]))
            == str(row["uploaded_to"])
        ]
        return {"data": rows, "total": len(rows)}

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        parts = request.url.path.removeprefix("/api/image-gallery/").split("/")
        if request.url.path.startswith("/api/image-gallery/") and parts[0].isdigit():
            image_id = int(parts[0])
            if request.method == "GET" and parts[1:] == ["data"] and image_id in self.data:
                self.requests.append(request)
                return httpx2.Response(
                    200, content=self.data[image_id], headers={"Content-Type": "image/png"}
                )
            if request.method == "GET" and not parts[1:] and image_id in self.images:
                self.requests.append(request)
                body = self.details.get(image_id, self.images[image_id])
                return httpx2.Response(200, json=body)
        return super().handler(request)


@pytest.fixture
def gallery() -> Gallery:
    return Gallery()


@pytest.fixture
def fake_bookstack(gallery: Gallery) -> FakeBookStack:
    return gallery


def server(make_server: MakeServer, **settings: Any) -> Any:
    return make_server(tools=TOOLS, toolsets="files", **settings)


async def call(srv: Any, tool: str, **args: Any) -> Any:
    async with Client(srv) as mcp:
        return await mcp.call_tool(tool, args)


async def error(srv: Any, tool: str, **args: Any) -> str:
    async with Client(srv) as mcp:
        result = await mcp.call_tool(tool, args, raise_on_error=False)
    assert result.is_error, f"{tool} succeeded"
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


def sent(fake: FakeBookStack, method: str) -> list[str]:
    return [r.url.path for r in fake.requests if r.method == method]


# -- toolset and visibility ------------------------------------------------------------


async def test_tools_are_in_the_files_toolset(make_server: MakeServer) -> None:
    assert not NAMES & set(await listed(make_server(tools=discover_tools())))
    tools = await listed(make_server(tools=discover_tools(), toolsets="files"))
    assert set(tools) >= NAMES
    for name in NAMES:
        tool = tools[name]
        assert tool.meta is not None and tool.annotations is not None
        tags = sorted(tool.meta["fastmcp"]["tags"])
        assert tags == (["files", "write"] if name in WRITE else ["files"])
        assert tool.annotations.read_only_hint is (name not in WRITE)
        assert tool.annotations.destructive_hint is False
        assert tool.annotations.open_world_hint is (name in WRITE)  # a source may be a URL
    assert tools["upload_image"].annotations.idempotent_hint is False  # type: ignore[union-attr]
    assert tools["update_image"].annotations.idempotent_hint is True  # type: ignore[union-attr]


async def test_write_tools_hidden_in_read_only_mode_and_without_a_write_entry(
    make_server: MakeServer,
) -> None:
    assert set(await listed(server(make_server, read_only=True))) == NAMES - WRITE
    assert set(await listed(server(make_server, scope="book:1=read"))) == NAMES - WRITE
    assert set(await listed(server(make_server, scope="book:1=write"))) == NAMES


async def test_read_image_advertises_its_output_schema(make_server: MakeServer) -> None:
    tool = (await listed(server(make_server)))["read_image"]
    assert tool.output_schema is not None
    assert set(tool.output_schema["properties"]) == set(ImageDetails.model_fields)


# -- list_images and read_image --------------------------------------------------------


async def test_list_images_by_page(make_server: MakeServer, gallery: Gallery) -> None:
    result = await call(server(make_server), "list_images", page_id=10, name_contains="50%_off")
    [request] = gallery.requests
    assert dict(request.url.params) == {
        "count": "20",
        "offset": "0",
        "sort": "-id",
        "filter[uploaded_to]": "10",
        "filter[name:like]": "%50\\%\\_off%",
    }
    assert result.structured_content == {
        "images": [
            {
                "id": 11,
                "name": "Image 11",
                "url": f"{BASE_URL}/uploads/images/gallery/2026-12/img-11.png",
                "type": "gallery",
                "uploaded_to": 10,
                "created_at": "2026-12-01T10:00:00.000000Z",
            }
        ],
        "total": 1,
        "offset": 0,
        "notes": [],
    }


async def test_read_image_returns_image_content(make_server: MakeServer, gallery: Gallery) -> None:
    result = await call(server(make_server), "read_image", id=11)
    _, picture = result.content
    assert isinstance(picture, mcp_types.ImageContent)
    assert picture.mime_type == "image/png"
    assert base64.b64decode(picture.data) == PNG
    out = result.structured_content
    assert (out["returned"], out["mime_type"], out["size_bytes"]) == (
        "image",
        "image/png",
        len(PNG),
    )
    assert out["markdown"].startswith("![Image 11](")
    assert out["display_url"].endswith("/scaled-1680-/img-11.png")
    assert sent(gallery, "GET") == ["/api/image-gallery/11", "/api/image-gallery/11/data"]


async def test_read_image_sends_avif_as_a_resource(
    make_server: MakeServer, gallery: Gallery
) -> None:
    gallery.data[11] = AVIF
    result = await call(server(make_server), "read_image", id=11)
    _, resource = result.content
    assert isinstance(resource, mcp_types.EmbeddedResource)
    assert isinstance(resource.resource, mcp_types.BlobResourceContents)
    assert resource.resource.mime_type == "image/avif"
    assert result.structured_content["returned"] == "resource"


async def test_read_image_without_data_or_over_max_bytes_returns_details(
    make_server: MakeServer, gallery: Gallery
) -> None:
    srv = server(make_server)
    details = await call(srv, "read_image", id=11, include_data=False)
    assert len(details.content) == 1
    assert details.structured_content["returned"] == "metadata"
    assert "/api/image-gallery/11/data" not in sent(gallery, "GET")

    large = await call(srv, "read_image", id=11, max_bytes=len(PNG) - 1)
    assert len(large.content) == 1
    assert large.structured_content["returned"] == "metadata"
    assert large.structured_content["notes"] == [
        f"The image file is over max_bytes ({len(PNG) - 1}); open url to see it. A larger "
        "max_bytes, up to 10000000, may fit it."
    ]


async def test_read_missing_image(make_server: MakeServer, gallery: Gallery) -> None:
    gallery.add("GET", "/api/image-gallery/5", {"error": {"code": 404, "message": "x"}}, 404)
    assert (await error(server(make_server), "read_image", id=5)).startswith(
        "BookStack error (HTTP 404): x"
    )


# -- upload_image ----------------------------------------------------------------------


def created(image_id: int, page_id: int, name: str, filename: str) -> dict[str, Any]:
    body = image(image_id, page_id, name=name)
    body["url"] = f"{BASE_URL}/uploads/images/gallery/2026-12/{filename}"
    return body


async def test_upload_sends_the_image_with_a_plain_file_name(
    make_server: MakeServer, gallery: Gallery
) -> None:
    name = "Схема сети: Übersicht.png"
    gallery.add("POST", "/api/image-gallery", created(30, 20, name, "ubersicht.png"))
    source = f"data:image/png;base64,{b64(PNG)}"
    srv = server(make_server)
    result = await call(srv, "upload_image", page_id=20, source=source, name=f" {name} ")
    parts = multipart(gallery.requests[-1])
    assert set(parts) == {"type", "uploaded_to", "name", "image"}
    assert parts["type"].get_payload(decode=True) == b"gallery"
    assert parts["uploaded_to"].get_payload(decode=True) == b"20"
    assert parts["name"].get_payload(decode=True) == name.encode()
    assert parts["image"].get_filename() == "ubersicht.png"
    assert parts["image"].get_content_type() == "image/png"
    assert parts["image"].get_payload(decode=True) == PNG
    out = result.structured_content
    assert (out["id"], out["uploaded_to"], out["notes"]) == (30, 20, [])
    assert out["markdown"].startswith(f"![{name}](")


async def test_upload_names_an_unnamed_image_after_its_type(
    make_server: MakeServer, gallery: Gallery
) -> None:
    gallery.add("POST", "/api/image-gallery", created(30, 20, "image.jpg", "image.jpg"))
    await call(server(make_server), "upload_image", page_id=20, source=b64(JPEG), type="gallery")
    parts = multipart(gallery.requests[-1])
    assert parts["name"].get_payload(decode=True) == b"image.jpg"
    assert parts["image"].get_filename() == "image.jpg"
    assert parts["image"].get_content_type() == "image/jpeg"


async def test_upload_notes_a_stored_url_without_the_file_name(
    make_server: MakeServer, gallery: Gallery
) -> None:
    gallery.add("POST", "/api/image-gallery", created(30, 20, "a", "cut-sho"))
    result = await call(server(make_server), "upload_image", page_id=20, source=b64(PNG), name="a")
    [note] = result.structured_content["notes"]
    assert note.startswith("BookStack's stored URL for the image does not end in the file name")


@pytest.mark.parametrize(
    ("source", "args", "expected"),
    [
        ("not base64!", {}, "source is not valid base64, a data URL or an http or https URL"),
        (b64(b"<svg></svg>"), {}, "source is not a JPEG, PNG, GIF, WebP or AVIF image"),
        ("data:image/png,%89PNG", {}, "source is a data URL without base64 data"),
        ("", {}, "String should have at least 1 character"),
        ("   ", {}, "source holds an empty file"),
        (b64(JPEG), {"type": "drawio"}, "type drawio takes only PNG files"),
        (b64(PNG), {"name": "  "}, "name must not be empty"),
        (b64(PNG), {"name": "x" * 181}, "String should have at most 180 characters"),
    ],
)
async def test_bad_upload_input_is_refused_before_any_request(
    make_server: MakeServer, gallery: Gallery, source: str, args: dict[str, Any], expected: str
) -> None:
    message = await error(server(make_server), "upload_image", page_id=20, source=source, **args)
    assert expected in message
    assert gallery.requests == []


async def test_upload_over_the_limit_is_refused_before_any_request(
    make_server: MakeServer, gallery: Gallery
) -> None:
    srv = server(make_server, max_upload_bytes=len(PNG) - 1)
    message = await error(srv, "upload_image", page_id=20, source=b64(PNG))
    assert message.startswith("The image is larger than this server's upload limit")
    assert gallery.requests == []


async def test_upload_from_a_url_with_url_fetch_off_is_refused(
    make_server: MakeServer, gallery: Gallery
) -> None:
    srv = server(make_server, url_fetch=False)
    message = await error(srv, "upload_image", page_id=20, source="https://img.example/a.png")
    assert message.startswith("Fetching images from URLs is turned off on this server")
    assert sent(gallery, "POST") == []


async def test_upload_from_a_private_address_is_refused(
    make_server: MakeServer, gallery: Gallery
) -> None:
    message = await error(
        server(make_server), "upload_image", page_id=20, source="http://169.254.169.254/a.png"
    )
    assert message == (
        "Refused the URL: 169.254.169.254 is a link-local address; only public addresses can "
        "be fetched."
    )
    assert sent(gallery, "POST") == []


async def test_upload_validation_error_names_the_fields(
    make_server: MakeServer, gallery: Gallery
) -> None:
    gallery.add(
        "POST",
        "/api/image-gallery",
        {"error": {"code": 422, "message": "invalid", "validation": {"image": ["Too big."]}}},
        status=422,
    )
    message = await error(server(make_server), "upload_image", page_id=20, source=b64(PNG))
    assert message.startswith("BookStack error (HTTP 422): invalid Field errors: image: Too big.")


# -- update_image ----------------------------------------------------------------------


async def test_update_renames_and_replaces_with_put_override(
    make_server: MakeServer, gallery: Gallery
) -> None:
    gallery.add("POST", "/api/image-gallery/21", image(21, 20, name="New"))
    result = await call(server(make_server), "update_image", id=21, name="New", source=b64(PNG))
    request = gallery.requests[-1]
    parts = multipart(request)
    assert parts["_method"].get_payload(decode=True) == b"PUT"
    assert parts["name"].get_payload(decode=True) == b"New"
    assert parts["image"].get_filename() == "image.png"
    assert parts["image"].get_payload(decode=True) == PNG
    assert result.structured_content["name"] == "New"


async def test_update_name_only_sends_no_file(make_server: MakeServer, gallery: Gallery) -> None:
    gallery.add("POST", "/api/image-gallery/21", image(21, 20, name="New"))
    await call(server(make_server), "update_image", id=21, name="New")
    assert form_fields(gallery.requests[-1]) == {"name": "New", "_method": "PUT"}


async def test_update_with_another_type_is_refused_before_sending(
    make_server: MakeServer, gallery: Gallery
) -> None:
    message = await error(server(make_server), "update_image", id=21, source=b64(JPEG))
    assert message.startswith("source is a JPEG image, but image 21 is a .png file;")
    assert sent(gallery, "POST") == []


async def test_update_without_changes_is_refused(make_server: MakeServer, gallery: Gallery) -> None:
    message = await error(server(make_server), "update_image", id=21)
    assert message.startswith("Give name, source or both")
    assert gallery.requests == []


async def test_update_missing_image_looks_missing(
    make_server: MakeServer, gallery: Gallery
) -> None:
    message = await error(server(make_server), "update_image", id=5, name="New")
    assert message.startswith(MISSING_IMAGE)
    assert sent(gallery, "POST") == []


# -- scope -----------------------------------------------------------------------------


async def test_list_images_keeps_only_images_on_pages_in_the_scope(
    make_server: MakeServer, gallery: Gallery
) -> None:
    srv = server(make_server, scope=SCOPE)
    everything = await call(srv, "list_images")
    assert [row["id"] for row in everything.structured_content["images"]] == [21, 11]
    assert everything.structured_content["total"] == 2
    assert SECRET not in str(everything.content)

    for page_id in (90, 99):
        gallery.requests.clear()
        outside = await call(srv, "list_images", page_id=page_id)
        assert outside.structured_content == {"images": [], "total": 0, "offset": 0, "notes": []}
        assert "/api/image-gallery" not in sent(gallery, "GET")


async def test_list_images_says_when_the_pages_were_too_many_to_check(
    make_server: MakeServer, gallery: Gallery
) -> None:
    def pages(request: httpx2.Request) -> dict[str, Any]:
        offset = int(request.url.params.get("offset", "0"))
        rows = [{"id": 10 if offset == 0 else 1000 + offset, "book_id": 1}] * 500
        return {"data": rows, "total": 6000}

    gallery.add("GET", "/api/pages", pages)
    result = await call(server(make_server, scope=SCOPE), "list_images")
    assert [row["id"] for row in result.structured_content["images"]] == [11]
    [note] = result.structured_content["notes"]
    assert note.startswith("BookStack lists more than 5000 pages; only images on the first 5000")


async def test_read_image_outside_fails_like_a_missing_one(
    make_server: MakeServer, gallery: Gallery
) -> None:
    srv = server(make_server, scope=SCOPE)
    outside = await error(srv, "read_image", id=91)
    on_missing_page = await error(srv, "read_image", id=98)
    missing = await error(srv, "read_image", id=5)
    assert outside == on_missing_page == missing
    assert outside.startswith(MISSING_IMAGE)
    assert SECRET not in outside
    assert not [p for p in sent(gallery, "GET") if p.startswith("/api/image-gallery/")]

    inside = await call(srv, "read_image", id=11)
    assert inside.structured_content["returned"] == "image"


async def test_read_image_moved_outside_meanwhile_fails_like_a_missing_one(
    make_server: MakeServer, gallery: Gallery
) -> None:
    # Listed on page 10 (in the scope), but on page 90 by the time its details are read.
    gallery.details[11] = image(11, 90, name=SECRET)
    srv = server(make_server, scope=SCOPE)
    moved = await error(srv, "read_image", id=11)
    assert moved == await error(srv, "read_image", id=5)
    assert SECRET not in moved
    assert "/api/image-gallery/11/data" not in sent(gallery, "GET")


async def test_upload_to_a_read_book_is_refused_before_the_upload(
    make_server: MakeServer, gallery: Gallery
) -> None:
    srv = server(make_server, scope=SCOPE)
    message = await error(srv, "upload_image", page_id=10, source=b64(PNG))
    assert message.startswith("Book 1 is read-only for this server")
    assert sent(gallery, "POST") == []


async def test_upload_outside_fails_like_a_missing_page_without_fetching(
    make_server: MakeServer, gallery: Gallery
) -> None:
    srv = server(make_server, scope=SCOPE)
    outside = await error(srv, "upload_image", page_id=90, source="https://img.example/a.png")
    missing = await error(srv, "upload_image", page_id=99, source="https://img.example/a.png")
    assert outside == missing
    assert outside.startswith("BookStack error (HTTP 404): Page not found.")
    assert sent(gallery, "POST") == []


async def test_update_image_on_a_read_book_or_outside_is_refused_before_writing(
    make_server: MakeServer, gallery: Gallery
) -> None:
    srv = server(make_server, scope=SCOPE)
    read_only = await error(srv, "update_image", id=11, name="New")
    outside = await error(srv, "update_image", id=91, name="New")
    assert read_only.startswith("Book 1 is read-only for this server")
    assert outside == await error(srv, "update_image", id=5, name="New")
    assert outside.startswith(MISSING_IMAGE)
    assert SECRET not in outside
    assert sent(gallery, "POST") == []

    gallery.add("POST", "/api/image-gallery/21", image(21, 20, name="New"))
    written = await call(srv, "update_image", id=21, name="New")
    assert written.structured_content["name"] == "New"
