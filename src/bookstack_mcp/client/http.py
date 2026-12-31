"""The async BookStack API client.

Every request goes through ``BookStackClient._request``: it waits for a rate-limit token, sends
the request, logs it, maps errors, and retries what the retry policy allows. Retries and rate
limiting belong there and nowhere else.
"""

from __future__ import annotations

import asyncio
import codecs
import json
import logging
import ssl
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http.cookiejar import Cookie, CookieJar, CookiePolicy
from os import PathLike
from pathlib import Path
from types import TracebackType
from typing import IO, Any, Protocol, Self

import httpx2
from pydantic import BaseModel, ConfigDict

from bookstack_mcp import __version__
from bookstack_mcp.client.endpoints import SYSTEM_READ, find
from bookstack_mcp.client.errors import (
    API_ACCESS_MESSAGE,
    BookStackError,
    BookStackForbidden,
    BookStackResponseTooLarge,
    BookStackServerError,
    BookStackUnavailable,
    error_for_status,
)
from bookstack_mcp.client.links import Links
from bookstack_mcp.client.ratelimit import (
    DEFAULT_BURST,
    DEFAULT_REQUESTS_PER_MINUTE,
    Clock,
    Sleep,
    TokenBucket,
)
from bookstack_mcp.client.retry import IDEMPOTENT_METHODS, RetryPolicy
from bookstack_mcp.client.version import Features, Version, parse_version

logger = logging.getLogger(__name__)

MAX_COUNT = 500
"""BookStack's largest ``count`` on list endpoints."""

MAX_ERROR_BODY_BYTES = 64 * 1024
"""How much of an error response is read to find BookStack's message."""

MAX_JSON_BYTES = 64 * 1024 * 1024
"""The default ceiling on a JSON answer (`BOOKSTACK_MCP_MAX_JSON_BYTES`). A larger answer is
refused by its Content-Length before any of it is read, or else as soon as the streamed body
passes the ceiling. It bounds the bytes read, not the memory parsing them takes, which is
several times more.

The largest answers hold a page: a page or revision read, and a page create or update, which
answers with the page. They carry its content three times (stored `raw_html`, `markdown`, and
`html` rendered with its includes), and BookStack's JSON escapes every `/` and non-ASCII
character (`\\u0436`: six bytes for two). No storage limit bounds them: the rendered `html`
holds every page an include tag names, three levels deep (`Page::forJsonDisplay`,
`PageContent::render`), so a small page can answer with more than one save may hold
(`max_allowed_packet`: 16 MiB on MariaDB, 64 MiB on MySQL 8). Tools cut a page into chunks only
after reading it whole, so the ceiling is a bound on memory rather than on page size: 64 MiB
holds three times the 20 MiB a page's text export may have (`tools.export.MAX_TEXT_BYTES`), and
a larger page can be read with a larger setting. Only the endpoints marked `large_answer`
(`client.endpoints`) are read up to it; every other JSON answer up to `MAX_SMALL_JSON_BYTES`.
Text and binary reads (`get_text`, `get_bytes`: exports, files, attachments) have limits of
their own."""

_MIB = 1024 * 1024

MAX_SMALL_JSON_BYTES = 8 * _MIB
"""The ceiling on a JSON answer without page content, or `max_json_bytes` if that is lower:
list pages (500 rows at most), search results, `/api/system` (startup and the health check),
the details of an image or attachment, and the answers to writes other than a page's. They stay
far below it. Parsing JSON of many small objects takes some 25 times its size in memory, so
these answers are cut off long before the page ceiling. So is the answer to a path the endpoint
registry does not list: only the endpoints marked `large_answer` may answer with more."""

DEFAULT_TIMEOUT = 30.0

NOT_CHARSETS = frozenset({"idna", "punycode", "unicode-escape", "raw-unicode-escape"})
"""Python codecs for domain names and string literals, which are not character sets for
text: decoding a page with them gives mojibake, or no text at all."""

ParamValue = str | int | float | bool | None
FileContent = bytes | IO[bytes]
FileSpec = FileContent | tuple[str, FileContent] | tuple[str, FileContent, str]


class SecretLike(Protocol):
    """Anything with ``get_secret_value()``, such as pydantic's ``SecretStr``."""

    def get_secret_value(self) -> str: ...


@dataclass(frozen=True)
class RawResponse:
    """A response whose body has been read in full (within any size limit)."""

    status_code: int
    headers: httpx2.Headers
    content: bytes | bytearray
    """`bytes` for a text or binary read; a JSON answer stays in the buffer it was read into."""

    @property
    def date(self) -> datetime | None:
        """The server's time when it answered (its ``Date`` header, to the second), if given."""
        try:
            date = parsedate_to_datetime(self.headers.get("date", ""))
        except (TypeError, ValueError):
            return None
        return date if date.tzinfo is not None else date.replace(tzinfo=UTC)  # HTTP dates are GMT

    @property
    def charset(self) -> str:
        content_type = self.headers.get("content-type", "")
        for part in content_type.split(";")[1:]:
            key, _, value = part.strip().partition("=")
            if key.lower() == "charset" and value:
                return value.strip("\"'")
        return "utf-8"


@dataclass(frozen=True)
class ListPage:
    """One page of a list endpoint: the ``data`` items and the ``total`` across all pages."""

    data: list[dict[str, Any]] = field(default_factory=list)
    total: int = 0
    date: datetime | None = None
    """The server's time when it answered, from its ``Date`` header."""


class SystemInfo(BaseModel):
    """``GET /api/system``."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    version: str
    instance_id: str
    app_name: str
    app_logo: str | None = None
    base_url: str
    version_assumed: bool = False
    """True when BookStack has not reported its version (it did not answer, or answered
    without a version number) and ``version`` is the oldest supported one, assumed in its
    place."""

    @property
    def version_tuple(self) -> Version:
        return parse_version(self.version)

    @property
    def features(self) -> Features:
        return Features.from_version(self.version)

    @property
    def links(self) -> Links:
        return Links(self.base_url)


def encode_value(value: ParamValue) -> str:
    """Query and form encoding: booleans become ``1``/``0`` (BookStack reads ``true`` wrongly)."""
    if isinstance(value, bool):
        return "1" if value else "0"
    if value is None:
        return ""
    return str(value)


def encode_params(params: Mapping[str, ParamValue] | None) -> dict[str, str]:
    """Encode query parameters, dropping ``None`` values."""
    if not params:
        return {}
    return {k: encode_value(v) for k, v in params.items() if v is not None}


def escape_like(term: str) -> str:
    """Escape `term` for a SQL LIKE pattern: backslash, `%` and `_` get a backslash."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def list_params(
    *,
    count: int | None = None,
    offset: int | None = None,
    sort: str | None = None,
    filters: Mapping[str, ParamValue] | None = None,
) -> dict[str, str]:
    """Query parameters for a list endpoint. ``count`` is clamped to 1..500."""
    params: dict[str, str] = {}
    if count is not None:
        params["count"] = str(max(1, min(count, MAX_COUNT)))
    if offset is not None:
        params["offset"] = str(max(0, offset))
    if sort:
        params["sort"] = sort
    for name, value in (filters or {}).items():
        if value is not None:
            params[f"filter[{name}]"] = encode_value(value)
    return params


def _ssl_verify(verify: bool | str | PathLike[str] | ssl.SSLContext) -> bool | ssl.SSLContext:
    """A path is a PEM file of CA certificates, or a directory of them named by subject hash
    (as ``openssl rehash`` names them), which OpenSSL reads as ``capath``."""
    if isinstance(verify, bool | ssl.SSLContext):
        return verify
    if Path(verify).is_dir():
        return ssl.create_default_context(capath=str(verify))
    return ssl.create_default_context(cafile=str(verify))


class _NoCookies(CookiePolicy):
    """Accept and send no cookie. The API needs only the token, and a session cookie would
    change who BookStack serves: with one, it answers every API call as the session's user. An
    unknown `/api/...` path reaches BookStack's web routes, whose answer starts a session for a
    guest, so one such request would turn every later call into a guest's."""

    netscape = False  # with both kinds off, the jar parses no `Set-Cookie`
    rfc2965 = False
    hide_cookie2 = True

    def set_ok(self, cookie: Cookie, request: Any) -> bool:
        return False

    def return_ok(self, cookie: Cookie, request: Any) -> bool:
        return False

    def domain_return_ok(self, domain: str, request: Any) -> bool:
        return False

    def path_return_ok(self, path: str, request: Any) -> bool:
        return False


def _api_path(path: str) -> str:
    return "/api/" + path.lstrip("/")


class BookStackClient:
    """Async client for the BookStack REST API.

    ``base_url`` is the instance URL without ``/api``; ``path`` arguments are relative to
    ``/api`` (``"/pages/12"``). Use as ``async with BookStackClient(...) as client`` or call
    ``aclose()``.

    ``requests_per_minute`` caps the requests in any 60 s (up to 10 may go at once);
    ``retry`` sets the retry policy. ``clock`` and ``sleep`` drive both and exist so tests
    need not wait for real. ``max_json_bytes`` is the largest JSON answer read (see
    ``MAX_JSON_BYTES``).
    """

    def __init__(
        self,
        base_url: str,
        token_id: str,
        token_secret: str | SecretLike,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        verify: bool | str | PathLike[str] | ssl.SSLContext = True,
        user_agent: str | None = None,
        transport: httpx2.AsyncBaseTransport | None = None,
        requests_per_minute: int = DEFAULT_REQUESTS_PER_MINUTE,
        retry: RetryPolicy | None = None,
        clock: Clock = time.monotonic,
        sleep: Sleep = asyncio.sleep,
        max_json_bytes: int = MAX_JSON_BYTES,
    ) -> None:
        secret = token_secret if isinstance(token_secret, str) else token_secret.get_secret_value()
        self.base_url = base_url.rstrip("/")
        self._http = httpx2.AsyncClient(
            base_url=self.base_url,
            headers={
                "Authorization": f"Token {token_id}:{secret}",
                "Accept": "application/json",
                "User-Agent": user_agent or f"bookstack-mcp/{__version__}",
            },
            timeout=timeout,
            verify=_ssl_verify(verify),
            follow_redirects=False,
            transport=transport,
            cookies=CookieJar(policy=_NoCookies()),
        )
        self._timeout = timeout
        self._max_json_bytes = max_json_bytes
        self._retry = retry or RetryPolicy()
        self._clock = clock
        self._sleep = sleep
        self._limiter = TokenBucket(
            requests_per_minute, burst=DEFAULT_BURST, clock=clock, sleep=sleep
        )

    def __repr__(self) -> str:
        return f"BookStackClient(base_url={self.base_url!r})"

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    # The single request path.

    def _json_ceiling(self, method: str, api_path: str) -> tuple[int, bool]:
        """The most of a JSON answer to read, and whether it is the large answers' ceiling:
        `max_json_bytes` only for an endpoint marked `large_answer`."""
        endpoint = find(method, api_path)
        if endpoint is not None and endpoint.large_answer:
            return self._max_json_bytes, True
        return min(MAX_SMALL_JSON_BYTES, self._max_json_bytes), False

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        json: Any = None,
        data: Mapping[str, str] | None = None,
        files: Mapping[str, FileSpec] | None = None,
        max_bytes: int | None = None,
        timeout: float | None = None,
        resend_slow: bool = True,
        retry: bool = True,
    ) -> RawResponse:
        """Send a request and return the response, or raise a ``BookStackError``.

        Each attempt first takes a token from the rate limiter. A failed attempt is retried as
        ``RetryPolicy`` allows: 429 for any method, 5xx, connection errors and timeouts only for
        GET, HEAD and OPTIONS. An upload is retried only if every file stream can be rewound.
        The retry budget bounds the whole call from its first attempt: the attempts, the waits
        between them and the waits for a retry's token all count, no retry starts once it is
        spent, and a retried read without its own ``timeout`` gets only what is left of it (a
        retried write keeps the full timeout, since it may be stored, and so does a call with
        its own ``timeout``). Logs one line per attempt
        and one per retry. The body is streamed and the read stops past a limit, or before it
        starts when the Content-Length is larger: ``max_bytes`` raises
        ``BookStackResponseTooLarge``; without it the limit is the endpoint's JSON ceiling
        (``_json_ceiling``), past which a ``BookStackError`` says so. ``timeout`` replaces the
        client's timeout for this request, retries included. With ``resend_slow=False`` a
        request that timed out after it was sent, or got a 504 from a proxy, is not sent again:
        BookStack may still be working on it, as on a large export. With ``retry=False`` it is
        sent once, however it fails.
        """
        api_path = _api_path(path)
        json_ceiling = self._json_ceiling(method, api_path)
        file_positions = _file_positions(files)
        await self._limiter.acquire()
        started = self._clock()
        waited_s = 0.0  # also counted on its own, in case the clock is coarse

        def spent_s() -> float:
            return max(waited_s, self._clock() - started)

        attempt = 1
        full_timeout = self._timeout if timeout is None else timeout
        attempt_timeout = full_timeout
        while True:
            try:
                return await self._send(
                    method,
                    api_path,
                    attempt,
                    params=params,
                    json=json,
                    data=data,
                    files=files,
                    max_bytes=max_bytes,
                    json_ceiling=json_ceiling,
                    timeout=attempt_timeout,
                )
            except BookStackError as error:
                if not retry or (not resend_slow and _slow(error)):
                    raise
                delay = self._retry.delay(method, error, attempt, spent_s())
                if delay is None or not _rewind_files(files, file_positions):
                    raise
                extra: dict[str, Any] = {
                    "method": method,
                    "path": api_path,
                    "attempt": attempt,
                    "retry_in_ms": round(delay * 1000),
                }
                if error.status is not None:
                    extra["status"] = error.status
                logger.info("bookstack retry", extra=extra)
                await self._sleep(delay)
                waited_s += delay
                slot = await self._limiter.reserve(max_wait=self._retry.budget_s - spent_s())
                if slot is None:  # the token would come after the budget is spent
                    raise
                waited_s += slot.wait
                left = self._retry.budget_s - spent_s()
                if left <= 0:  # the wait overran the budget: the retry is not sent
                    self._limiter.release(slot)
                    raise
                self._limiter.use(slot)
                if method.upper() in IDEMPOTENT_METHODS and timeout is None:
                    # A retried write (after a 429) may be stored; cutting its timeout could
                    # report a stored write as failed, so it keeps the full timeout. So does a
                    # call with its own timeout, such as an export BookStack needs time for.
                    attempt_timeout = min(full_timeout, left)
                attempt += 1

    async def _send(
        self,
        method: str,
        api_path: str,
        attempt: int,
        *,
        params: Mapping[str, str] | None,
        json: Any,
        data: Mapping[str, str] | None,
        files: Mapping[str, FileSpec] | None,
        max_bytes: int | None,
        json_ceiling: tuple[int, bool],
        timeout: float,
    ) -> RawResponse:
        """One attempt: send, read, map errors, and log one line."""
        started = time.monotonic()
        status: int | None = None
        try:
            async with self._http.stream(
                method,
                api_path,
                params=params,
                json=json,
                data=data,
                files=files,
                timeout=timeout,
            ) as response:
                status = response.status_code
                if status >= 300:
                    try:
                        error_body = bytes(
                            await _read_limited(response, MAX_ERROR_BODY_BYTES, truncate=True)
                        )
                    except httpx2.DecodingError:  # map the status without BookStack's message
                        error_body = b""
                    raise error_for_status(status, response.headers, error_body)
                body: bytes | bytearray
                if max_bytes is not None:
                    body = bytes(await _read_limited(response, max_bytes))
                else:
                    limit, large = json_ceiling
                    try:
                        body = await _read_limited(response, limit)
                    except BookStackResponseTooLarge:
                        raise _json_too_large(method, api_path, limit, large=large) from None
                return RawResponse(status, response.headers, body)
        except httpx2.DecodingError as exc:
            raise BookStackError(
                f"Could not decode BookStack's response to {method} {api_path} "
                f"({type(exc).__name__}).",
                hint="A proxy in front of BookStack may be sending a broken compressed body; "
                "check its compression settings.",
            ) from None
        except httpx2.TimeoutException as exc:
            raise BookStackUnavailable(
                f"BookStack did not answer {method} {api_path} in time ({type(exc).__name__}).",
                timed_out=not isinstance(exc, httpx2.ConnectTimeout | httpx2.PoolTimeout),
            ) from None
        except httpx2.TransportError as exc:
            raise BookStackUnavailable(
                f"Could not reach BookStack for {method} {api_path} ({type(exc).__name__})."
            ) from None
        finally:
            duration_ms = round((time.monotonic() - started) * 1000)
            extra: dict[str, Any] = {
                "method": method,
                "path": api_path,
                "duration_ms": duration_ms,
                "attempt": attempt,
            }
            if status is not None:
                extra["status"] = status
            logger.info("bookstack request", extra=extra)

    # JSON.

    async def get_json(
        self,
        path: str,
        params: Mapping[str, ParamValue] | None = None,
        *,
        timeout: float | None = None,
        retry: bool = True,
    ) -> Any:
        """``timeout`` replaces the client's timeout for this request; ``retry=False`` sends it
        once, for a read the caller can do without."""
        return _json(
            await self._request(
                "GET", path, params=encode_params(params), timeout=timeout, retry=retry
            )
        )

    async def post_json(self, path: str, body: Any) -> Any:
        return _json(await self._request("POST", path, json=body))

    async def put_json(self, path: str, body: Any) -> Any:
        return _json(await self._request("PUT", path, json=body))

    async def delete(self, path: str) -> None:
        await self._request("DELETE", path)

    async def post_multipart(
        self,
        path: str,
        data: Mapping[str, ParamValue],
        files: Mapping[str, FileSpec],
        method_override: str | None = None,
    ) -> Any:
        """Multipart ``POST``. ``method_override="PUT"`` adds ``_method=PUT`` (PHP ignores form
        bodies on real PUT requests)."""
        form = encode_params(data)
        if method_override is not None:
            form["_method"] = method_override.upper()
        return _json(await self._request("POST", path, data=form, files=files))

    # Exports and binary data.

    async def get_text(
        self,
        path: str,
        max_bytes: int,
        *,
        timeout: float | None = None,
        resend_slow: bool = True,
    ) -> str:
        """A text response, such as a markdown, plain-text or HTML export, read up to
        ``max_bytes``. Decoded with the response's charset, or as UTF-8 when Python has no
        character set of that name or cannot decode the text with it. ``timeout`` replaces the
        client's timeout for this request; ``resend_slow=False`` sends it only once when it
        times out or gets a 504."""
        if max_bytes < 0:
            raise ValueError("max_bytes must not be negative")
        raw = await self._request(
            "GET", path, max_bytes=max_bytes, timeout=timeout, resend_slow=resend_slow
        )
        try:
            codec = codecs.lookup(raw.charset).name
            if codec not in NOT_CHARSETS:
                return raw.content.decode(codec, errors="replace")
        except (LookupError, UnicodeError):  # no such codec, or none for text (base64)
            pass
        return raw.content.decode("utf-8", errors="replace")

    async def get_bytes(
        self,
        path: str,
        max_bytes: int,
        *,
        timeout: float | None = None,
        resend_slow: bool = True,
    ) -> bytes:
        """A binary response, such as a PDF export, read up to ``max_bytes``.

        ``timeout`` replaces the client's timeout for this request; ``resend_slow=False`` sends it
        only once when it times out or gets a 504.
        """
        if max_bytes < 0:
            raise ValueError("max_bytes must not be negative")
        raw = await self._request(
            "GET", path, max_bytes=max_bytes, timeout=timeout, resend_slow=resend_slow
        )
        return bytes(raw.content)  # already bytes: no copy

    # Lists.

    async def list_page(
        self,
        path: str,
        *,
        count: int | None = None,
        offset: int | None = None,
        sort: str | None = None,
        filters: Mapping[str, ParamValue] | None = None,
    ) -> ListPage:
        """One page of a list endpoint. ``filters={"draft": False}`` sends ``filter[draft]=0``."""
        params = list_params(count=count, offset=offset, sort=sort, filters=filters)
        raw = await self._request("GET", path, params=params)
        body = _json(raw)
        if not isinstance(body, Mapping) or not isinstance(body.get("data"), list):
            raise BookStackError(
                f"GET {_api_path(path)} did not return a list.",
                hint="Use list_page only with BookStack list endpoints.",
            )
        items = [item for item in body["data"] if isinstance(item, dict)]
        total = body.get("total")
        return ListPage(items, total if isinstance(total, int) else len(items), raw.date)

    # System.

    async def system(self) -> SystemInfo:
        """``GET /api/system``: version, instance id, app name and logo, base URL.

        The endpoint needs nothing but API access, so BookStack refuses it (403) only when the
        token has expired or its user lacks the "Access system API" permission. The hint names
        both, whatever language BookStack's message is in; its English message says which.
        """
        try:
            body = await self.get_json(SYSTEM_READ.path())
        except BookStackForbidden as exc:
            if exc.code is None or API_ACCESS_MESSAGE in exc.message:
                raise  # not BookStack's own answer (a proxy's), or one that says which
            raise BookStackForbidden(
                exc.message,
                status=exc.status,
                code=exc.code,
                hint=BookStackForbidden.expired_or_api_access_hint,
            ) from None
        try:
            return SystemInfo.model_validate(body)
        except ValueError:
            raise BookStackError(
                "GET /api/system returned an unexpected body.",
                hint="Check that BOOKSTACK_URL points at a BookStack instance.",
            ) from None


def _file_stream(spec: FileSpec) -> IO[bytes] | None:
    content = spec[1] if isinstance(spec, tuple) else spec
    return None if isinstance(content, bytes) else content


def _file_positions(files: Mapping[str, FileSpec] | None) -> dict[str, int | None]:
    """Where each file stream starts, so a retry can rewind it; ``None`` if it cannot seek,
    including a file-like object with only ``read()``."""
    positions: dict[str, int | None] = {}
    for name, spec in (files or {}).items():
        stream = _file_stream(spec)
        if stream is None:
            continue
        try:
            positions[name] = stream.tell() if stream.seekable() else None
        except (AttributeError, OSError, ValueError):
            positions[name] = None
    return positions


def _slow(error: BookStackError) -> bool:
    """A request BookStack may still be working on: it timed out after it was sent, or a proxy
    gave up waiting (504)."""
    if isinstance(error, BookStackUnavailable):
        return error.timed_out
    return isinstance(error, BookStackServerError) and error.status == 504


def _rewind_files(
    files: Mapping[str, FileSpec] | None, positions: Mapping[str, int | None]
) -> bool:
    """Rewind every file stream for a resend. ``False`` if one cannot be rewound: a stream that
    has been read cannot be sent again, so the request must not be retried."""
    for name, position in positions.items():
        if position is None:
            return False
        stream = _file_stream((files or {})[name])
        if stream is None:
            continue
        try:
            stream.seek(position)
        except (AttributeError, OSError, ValueError):
            return False
    return True


def _json_too_large(method: str, api_path: str, limit: int, *, large: bool) -> BookStackError:
    size = f"{limit // _MIB} MiB" if limit % _MIB == 0 else f"{limit} bytes"
    if method.upper() in IDEMPOTENT_METHODS:
        if not large:
            return BookStackError(
                f"BookStack's answer to {method} {api_path} is larger than {size}, the most the "
                "server reads as JSON without page content.",
                hint="Lists, search results and the like stay far below that; check that "
                "BOOKSTACK_URL points at BookStack.",
            )
        return BookStackError(
            f"BookStack's answer to {method} {api_path} is larger than {size}, the most the "
            "server reads as JSON.",
            hint="An answer with a page holds its content three times, and its HTML holds every "
            "page its include tags name; a book, chapter or shelf lists all its contents. Raise "
            "BOOKSTACK_MCP_MAX_JSON_BYTES to read it, or read it in BookStack itself; if nothing "
            "there is that large, check that BOOKSTACK_URL points at BookStack.",
        )
    return BookStackError(
        f"BookStack accepted {method} {api_path}, but its answer is larger than {size}, the "
        "most the server reads as JSON.",
        hint="The change was made; check the result in BookStack before trying again.",
    )


async def _read_limited(
    response: httpx2.Response, max_bytes: int, *, truncate: bool = False
) -> bytearray:
    """Read the (decoded) body, stopping past ``max_bytes``: truncate, or raise if not
    ``truncate``. Without ``truncate``, a Content-Length past ``max_bytes`` is refused before
    reading. The chunks go straight into one buffer, so the body is not held twice."""
    if not truncate:
        declared = response.headers.get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > max_bytes:
            raise BookStackResponseTooLarge(max_bytes)
    body = bytearray()
    async for chunk in response.aiter_bytes():
        if len(body) + len(chunk) > max_bytes:
            if truncate:
                body += chunk[: max_bytes - len(body)]
                break
            raise BookStackResponseTooLarge(max_bytes)
        body += chunk
    return body


def _json(raw: RawResponse) -> Any:
    """Parse a JSON answer. The text is decoded as `json.loads` decodes bytes, and the buffer
    it was read into is then emptied, so the bytes, the text and the parsed value are never
    all held at once: a large answer takes about twice its size while it is parsed, not three
    times."""
    if not raw.content or raw.content.isspace():  # no copy, unlike strip()
        return None
    try:
        text = raw.content.decode(json.detect_encoding(raw.content), "surrogatepass")
        if isinstance(raw.content, bytearray):
            raw.content.clear()
        return json.loads(text)
    except ValueError:
        raise BookStackError(
            "BookStack answered with a body that is not JSON.",
            status=raw.status_code,
            hint="Check that BOOKSTACK_URL is the BookStack instance URL without /api.",
        ) from None
