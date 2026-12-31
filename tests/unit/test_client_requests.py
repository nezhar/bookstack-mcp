"""Request building of BookStackClient, through httpx2.MockTransport.

These tests check what the client sends, never how BookStack answers.
"""

import gzip
import json
import logging
import tracemalloc
from collections.abc import Callable
from datetime import UTC, datetime
from http.cookiejar import CookieJar
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr

from bookstack_mcp import __version__
from bookstack_mcp.client import (
    BookStackClient,
    BookStackError,
    BookStackNotFound,
    BookStackResponseTooLarge,
    BookStackServerError,
)
from bookstack_mcp.client.http import (
    MAX_JSON_BYTES,
    MAX_SMALL_JSON_BYTES,
    _NoCookies,
    list_params,
)

Handler = Callable[[httpx2.Request], httpx2.Response]


def make_client(handler: Handler, **kwargs: Any) -> BookStackClient:
    return BookStackClient(
        "https://docs.example.com/",
        "tid",
        SecretStr("tsecret"),
        transport=httpx2.MockTransport(handler),
        **kwargs,
    )


class Recorder:
    def __init__(self, response: httpx2.Response | None = None) -> None:
        self.requests: list[httpx2.Request] = []
        self.response = response or httpx2.Response(200, json={"ok": True})

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        request.read()
        self.requests.append(request)
        return self.response

    @property
    def last(self) -> httpx2.Request:
        return self.requests[-1]


async def test_headers_and_url() -> None:
    rec = Recorder()
    async with make_client(rec) as client:
        assert await client.get_json("/pages/12") == {"ok": True}
    req = rec.last
    assert str(req.url) == "https://docs.example.com/api/pages/12"
    assert req.headers["Authorization"] == "Token tid:tsecret"
    assert req.headers["Accept"] == "application/json"
    assert req.headers["User-Agent"] == f"bookstack-mcp/{__version__}"


async def test_plain_string_secret_and_custom_user_agent() -> None:
    rec = Recorder()
    client = BookStackClient(
        "https://h", "a", "b", user_agent="x/1", transport=httpx2.MockTransport(rec)
    )
    await client.get_json("pages")
    await client.aclose()
    assert rec.last.url.path == "/api/pages"
    assert rec.last.headers["Authorization"] == "Token a:b"
    assert rec.last.headers["User-Agent"] == "x/1"


async def test_keeps_no_cookies() -> None:
    session = "bookstack_session=guest; path=/; httponly"
    rec = Recorder(httpx2.Response(404, text="Not found", headers={"Set-Cookie": session}))
    async with make_client(rec) as client:
        for path in ("/no-such-route", "/pages/1"):
            with pytest.raises(BookStackNotFound):
                await client.get_json(path)
        assert list(client._http.cookies.jar) == []
    assert [r.headers.get("Cookie") for r in rec.requests] == [None, None]


async def test_reads_no_set_cookie_header() -> None:
    policy = _NoCookies()
    seen: list[object] = []
    policy.set_ok = lambda cookie, request: bool(seen.append(cookie))  # type: ignore[method-assign]
    jar = CookieJar(policy=policy)
    response = httpx2.Response(
        200, headers={"Set-Cookie": "a=b; path=/"}, request=httpx2.Request("GET", "https://h/")
    )
    httpx2.Cookies(jar).extract_cookies(response)
    assert seen == [] and list(jar) == []


async def test_a_best_effort_read_is_sent_once_with_its_timeout() -> None:
    rec = Recorder(httpx2.Response(503, text="down"))
    async with make_client(rec) as client:
        with pytest.raises(BookStackServerError):
            await client.get_json("/pages/1", timeout=5.0, retry=False)
    [request] = rec.requests
    assert request.extensions["timeout"]["read"] == 5.0


def test_repr_hides_token() -> None:
    client = make_client(Recorder())
    assert "tsecret" not in repr(client)


def test_filter_encoding() -> None:
    params = list_params(filters={"draft": False, "book_id": 3, "name:like": "%intro%"})
    assert params == {
        "filter[draft]": "0",
        "filter[book_id]": "3",
        "filter[name:like]": "%intro%",
    }
    assert list_params(filters={"template": True}) == {"filter[template]": "1"}


def test_count_clamped() -> None:
    assert list_params(count=1000)["count"] == "500"
    assert list_params(count=500)["count"] == "500"
    assert list_params(count=20, offset=40, sort="-updated_at") == {
        "count": "20",
        "offset": "40",
        "sort": "-updated_at",
    }


async def test_list_page_query() -> None:
    rec = Recorder(httpx2.Response(200, json={"data": [], "total": 0}))
    async with make_client(rec) as client:
        await client.list_page(
            "/pages", count=900, offset=2, sort="name", filters={"draft": True, "book_id": 3}
        )
    query = dict(rec.last.url.params)
    assert query == {
        "count": "500",
        "offset": "2",
        "sort": "name",
        "filter[draft]": "1",
        "filter[book_id]": "3",
    }
    assert b"true" not in rec.last.url.query


@pytest.mark.parametrize(
    ("date", "expected"),
    [
        ("Tue, 01 Dec 2026 10:00:00 GMT", datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)),
        ("Tue, 01 Dec 2026 10:00:00", datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)),
        ("yesterday", None),
        (None, None),
    ],
)
async def test_list_page_tells_the_server_time(date: str | None, expected: datetime | None) -> None:
    headers = {"Date": date} if date is not None else {}
    rec = Recorder(httpx2.Response(200, json={"data": [], "total": 0}, headers=headers))
    async with make_client(rec) as client:
        listed = await client.list_page("/pages")
    assert listed.date == expected


async def test_get_json_encodes_booleans() -> None:
    rec = Recorder()
    async with make_client(rec) as client:
        await client.get_json("/search", params={"query": "x", "flag": False, "skip": None})
    assert dict(rec.last.url.params) == {"query": "x", "flag": "0"}


async def test_post_and_put_json() -> None:
    rec = Recorder()
    async with make_client(rec) as client:
        await client.post_json("/pages", {"name": "A", "book_id": 1})
        assert rec.last.method == "POST"
        assert json.loads(rec.last.content) == {"name": "A", "book_id": 1}
        await client.put_json("/pages/1", {"name": "B"})
        assert rec.last.method == "PUT"
        assert json.loads(rec.last.content) == {"name": "B"}


async def test_delete_with_empty_body() -> None:
    rec = Recorder(httpx2.Response(204))
    async with make_client(rec) as client:
        await client.delete("/pages/1")
    assert rec.last.method == "DELETE"


async def test_multipart_method_override() -> None:
    rec = Recorder()
    async with make_client(rec) as client:
        await client.post_multipart(
            "/attachments/5",
            {"name": "f", "uploaded_to": 9},
            {"file": ("a.txt", b"hello", "text/plain")},
            method_override="PUT",
        )
    req = rec.last
    assert req.method == "POST"
    assert req.headers["content-type"].startswith("multipart/form-data")
    assert b'name="_method"\r\n\r\nPUT' in req.content
    assert b'name="uploaded_to"\r\n\r\n9' in req.content
    assert b'filename="a.txt"' in req.content


async def test_multipart_without_override() -> None:
    rec = Recorder()
    async with make_client(rec) as client:
        await client.post_multipart("/attachments", {"name": "f"}, {"file": ("a", b"x")})
    assert b"_method" not in rec.last.content


async def test_get_text_decodes_charset() -> None:
    body = "Grüße".encode("latin-1")
    rec = Recorder(
        httpx2.Response(200, content=body, headers={"content-type": "text/plain; charset=latin-1"})
    )
    async with make_client(rec) as client:
        assert await client.get_text("/pages/1/export/plaintext", max_bytes=100) == "Grüße"


@pytest.mark.parametrize(
    "charset",
    [
        "x-unknown",
        "base64",
        "undefined",
        "idna",
        "punycode",
        "unicode_escape",
        "raw_unicode_escape",
    ],
)
async def test_get_text_falls_back_to_utf8_for_an_unusable_charset(charset: str) -> None:
    # Codecs Python knows that are not character sets: "base64" is not a text encoding;
    # "undefined" always fails; "idna" fails on these bytes, and "punycode" fails or (on
    # Python 3.14) returns ""; the escape codecs, made for string literals, return mojibake.
    body = "Grüße".encode()
    rec = Recorder(
        httpx2.Response(
            200, content=body, headers={"content-type": f"text/plain; charset={charset}"}
        )
    )
    async with make_client(rec) as client:
        assert await client.get_text("/pages/1/export/plaintext", max_bytes=100) == "Grüße"


async def test_get_text_within_limit() -> None:
    rec = Recorder(httpx2.Response(200, text="# Title"))
    async with make_client(rec) as client:
        assert await client.get_text("/pages/1/export/markdown", max_bytes=7) == "# Title"


async def test_get_text_stops_past_limit() -> None:
    rec = Recorder(httpx2.Response(200, text="x" * 50))
    async with make_client(rec) as client:
        with pytest.raises(BookStackResponseTooLarge) as info:
            await client.get_text("/pages/1/export/markdown", max_bytes=10)
    assert info.value.max_bytes == 10


async def test_get_bytes_within_limit() -> None:
    rec = Recorder(httpx2.Response(200, content=b"%PDF-1234"))
    async with make_client(rec) as client:
        assert await client.get_bytes("/pages/1/export/pdf", max_bytes=9) == b"%PDF-1234"


async def test_get_bytes_stops_past_limit_while_streaming() -> None:
    sent: list[int] = []

    async def chunks() -> Any:
        for _ in range(100):
            sent.append(1)
            yield b"x" * 1000

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=chunks())

    async with make_client(handler) as client:
        with pytest.raises(BookStackResponseTooLarge) as info:
            await client.get_bytes("/pages/1/export/pdf", max_bytes=2500)
    assert info.value.max_bytes == 2500
    assert len(sent) < 100


async def test_get_bytes_rejects_declared_length() -> None:
    rec = Recorder(httpx2.Response(200, content=b"x" * 50))
    async with make_client(rec) as client:
        with pytest.raises(BookStackResponseTooLarge):
            await client.get_bytes("/image-gallery/1/data", max_bytes=10)


class Body:
    """A response body sent in chunks, counting how many were taken."""

    def __init__(self, chunks: int, size: int = 1000) -> None:
        self.chunks, self.size, self.taken = chunks, size, 0

    async def __aiter__(self) -> Any:
        for _ in range(self.chunks):
            self.taken += 1
            yield b" " * self.size


async def test_json_past_the_declared_ceiling_is_refused_unread() -> None:
    body = Body(chunks=1)
    headers = {"content-length": str(MAX_JSON_BYTES + 1), "content-type": "application/json"}
    rec = Recorder(httpx2.Response(200, headers=headers, content=body))
    async with make_client(rec) as client:
        with pytest.raises(BookStackError) as info:
            await client.get_json("/pages/1")
    assert not isinstance(info.value, BookStackResponseTooLarge)
    assert info.value.message == (
        "BookStack's answer to GET /api/pages/1 is larger than 64 MiB, the most the server "
        "reads as JSON."
    )
    assert "include tags" in info.value.hint
    assert "BOOKSTACK_MCP_MAX_JSON_BYTES" in info.value.hint
    assert "BOOKSTACK_URL" in info.value.hint
    assert body.taken == 0


async def test_json_past_the_ceiling_stops_while_streaming() -> None:
    body = Body(chunks=100)

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=body)

    async with make_client(handler, max_json_bytes=2500) as client:
        with pytest.raises(BookStackError, match="larger than 2500 bytes") as info:
            await client.list_page("/pages")
    assert not isinstance(info.value, BookStackResponseTooLarge)
    assert body.taken == 3


async def test_answer_without_page_content_has_a_lower_ceiling() -> None:
    # Parsing many small objects takes far more memory than their bytes, so a list answer is
    # refused well before the ceiling for a page; a page read of the same size is read.
    answer = json.dumps({"data": [], "total": 0, "html": "x" * MAX_SMALL_JSON_BYTES}).encode()
    assert MAX_SMALL_JSON_BYTES < len(answer) < MAX_JSON_BYTES
    rec = Recorder(httpx2.Response(200, content=answer))
    async with make_client(rec) as client:
        with pytest.raises(BookStackError) as info:
            await client.list_page("/pages")
        assert len((await client.get_json("/pages/1"))["html"]) == MAX_SMALL_JSON_BYTES
    assert info.value.message == (
        "BookStack's answer to GET /api/pages is larger than 8 MiB, the most the server reads "
        "as JSON without page content."
    )
    assert "BOOKSTACK_URL" in info.value.hint


async def test_path_outside_the_registry_has_the_lower_ceiling() -> None:
    # Only the endpoints the registry marks as large may answer with more than 8 MiB.
    answer = json.dumps({"id": 1, "html": "x" * MAX_SMALL_JSON_BYTES}).encode()
    rec = Recorder(httpx2.Response(200, content=answer))
    async with make_client(rec) as client:
        with pytest.raises(BookStackError) as info:
            await client.get_json("/users/1")
        assert (await client.get_json("/pages/1"))["id"] == 1
    assert info.value.message == (
        "BookStack's answer to GET /api/users/1 is larger than 8 MiB, the most the server reads "
        "as JSON without page content."
    )


@pytest.mark.parametrize("path", ["/books/1", "/chapters/1", "/shelves/1", "/revisions/1"])
async def test_reads_with_unpaged_contents_or_a_page_have_the_page_ceiling(path: str) -> None:
    rec = Recorder(httpx2.Response(200, content=b'{"id": 1}'))
    async with make_client(rec, max_json_bytes=8) as client:
        with pytest.raises(BookStackError) as info:
            await client.get_json(path)
    assert info.value.message.endswith("larger than 8 bytes, the most the server reads as JSON.")
    assert "BOOKSTACK_MCP_MAX_JSON_BYTES" in info.value.hint


async def test_compressed_answer_is_measured_unpacked() -> None:
    # A small gzip body that unpacks past the ceiling is refused while it streams.
    packed = gzip.compress(b" " * (MAX_SMALL_JSON_BYTES + 1))
    assert len(packed) < 64 * 1024
    headers = {"content-encoding": "gzip", "content-type": "application/json"}
    rec = Recorder(httpx2.Response(200, headers=headers, content=packed))
    async with make_client(rec) as client:
        with pytest.raises(BookStackError, match="larger than 8 MiB"):
            await client.list_page("/pages")


async def test_page_answer_is_parsed_in_about_twice_its_size() -> None:
    # The chunks go into one buffer, which is emptied once decoded: the bytes, the text and the
    # parsed page are never all held at once (that took three times the answer's size).
    answer = json.dumps({"id": 1, "html": "x" * (4 * 1024 * 1024)}).encode()

    class Chunks:
        async def __aiter__(self) -> Any:
            for start in range(0, len(answer), 64 * 1024):
                yield bytes(bytearray(answer[start : start + 64 * 1024]))  # a fresh chunk

    async with make_client(lambda _request: httpx2.Response(200, content=Chunks())) as client:
        tracemalloc.start()
        try:
            page = await client.get_json("/pages/1")
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    assert len(page["html"]) == 4 * 1024 * 1024
    assert peak < 2.5 * len(answer)


async def test_json_up_to_the_ceiling_is_read() -> None:
    answer = json.dumps({"id": 1, "html": "x" * 100}).encode()
    rec = Recorder(httpx2.Response(200, content=answer))
    async with make_client(rec, max_json_bytes=len(answer)) as client:
        assert (await client.get_json("/pages/1"))["id"] == 1


@pytest.mark.parametrize("method", ["POST", "PUT"])
async def test_write_answer_past_the_ceiling_says_the_write_was_accepted(method: str) -> None:
    rec = Recorder(httpx2.Response(200, content=b" " * 100))
    async with make_client(rec, max_json_bytes=10) as client:
        with pytest.raises(BookStackError) as info:
            if method == "POST":
                await client.post_json("/pages", {"name": "x"})
            else:
                await client.put_json("/pages/1", {"name": "x"})
    assert info.value.message.startswith(f"BookStack accepted {method} /api/pages")
    assert "larger than 10 bytes" in info.value.message
    assert "The change was made" in info.value.hint
    assert len(rec.requests) == 1


async def test_text_and_binary_reads_keep_their_own_limits() -> None:
    rec = Recorder(httpx2.Response(200, content=b"x" * 50))
    async with make_client(rec, max_json_bytes=10) as client:
        assert await client.get_bytes("/pages/1/export/pdf", max_bytes=50) == b"x" * 50
        assert await client.get_text("/pages/1/export/plaintext", max_bytes=50) == "x" * 50


async def test_timeout_for_one_request() -> None:
    rec = Recorder(httpx2.Response(200, content=b"%PDF"))
    async with make_client(rec, timeout=30) as client:
        await client.get_bytes("/pages/1/export/pdf", max_bytes=10, timeout=120)
        await client.get_text("/pages/1/export/html", max_bytes=10, timeout=90)
        await client.get_text("/pages/1/export/markdown", max_bytes=10)
    assert [r.extensions["timeout"]["read"] for r in rec.requests] == [120, 90, 30]


async def test_one_log_line_per_request(caplog: pytest.LogCaptureFixture) -> None:
    rec = Recorder()
    caplog.set_level(logging.INFO, logger="bookstack_mcp.client.http")
    async with make_client(rec) as client:
        await client.get_json("/pages", params={"secret_query": "q"})
    [record] = caplog.records
    assert record.method == "GET"  # type: ignore[attr-defined]
    assert record.path == "/api/pages"  # type: ignore[attr-defined]
    assert record.status == 200  # type: ignore[attr-defined]
    assert isinstance(record.duration_ms, int)  # type: ignore[attr-defined]
    assert "secret_query" not in caplog.text
    assert "tsecret" not in caplog.text
