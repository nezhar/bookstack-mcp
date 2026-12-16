"""Fetch an image from a public URL, so that a prompt cannot make the server reach internal hosts.

`fetch_image` is the only way the server fetches a URL it was given. The rules:

- The URL is `http` or `https`, has a host, port 80 or 443 (so that the server cannot be made
  to scan other ports, its own public addresses' included), and no user name or password.
  httpx2 parses it, the same parser that sends the request.
- The host is resolved with `getaddrinfo`, in a thread, and every address it resolves to must be
  public (`public_address_problem`): `is_global`, and none of loopback, private, link-local
  (which covers `169.254.169.254`), multicast, reserved, unspecified, `100.64.0.0/10`,
  `192.0.0.0/24`, `fc00::/7`, `fec0::/10` or `3fff::/20`, nor an IPv6 address with a zone ID.
  The explicit ranges give the same answer on every Python version.
- An address under the well-known NAT64 prefix `64:ff9b::/96`, which DNS64 gives IPv4-only hosts
  on IPv6-only networks, is judged by the IPv4 address it carries. Any other IPv6 address that
  carries an IPv4 address (IPv4-mapped, IPv4-compatible, 6to4, Teredo, the local-use NAT64
  prefix `64:ff9b:1::/48`) is refused whatever the IPv4 address. A network-specific NAT64
  prefix cannot be told from any other IPv6 address, so the IPv4 address behind one is not
  checked.
- The request goes to a checked address, never to the name, so the name cannot resolve to
  another address between the check and the connection. The `Host` header and, for `https`,
  the TLS server name and certificate check (httpcore2's `sni_hostname` request extension)
  stay those of the host in the URL.
- At most `MAX_REDIRECTS` redirects are followed, each target checked like the first URL; one
  from `https` to plain `http` is refused.
- Every request gets a new transport and asks for its connection to be closed, so no
  connection verified for one host name serves another.
- No proxy, `.netrc` or cookies; the body is asked for uncompressed and refused if it comes
  compressed. It is streamed and refused past `max_bytes`; `Content-Length` only refuses early.
- The body must be a JPEG, PNG, GIF, WebP or AVIF image by its first bytes, whatever the
  `Content-Type` says.

Errors are `FetchError`, whose message says why, without any of the response body.
"""

from __future__ import annotations

import asyncio
import io
import ipaddress
import socket
import ssl
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import httpx2

from bookstack_mcp import __version__
from bookstack_mcp.config import Settings

__all__ = [
    "CONNECT_TRY_S",
    "DEFAULT_MAX_BYTES",
    "IMAGE_TYPES",
    "MAX_REDIRECTS",
    "FetchError",
    "FetchedFile",
    "ImageType",
    "Resolver",
    "TransportFactory",
    "fetch_image",
    "public_address_problem",
    "require_url_fetch",
    "resolve",
    "sniff_image",
]

DEFAULT_MAX_BYTES = 50_000 * 1024
"""BookStack's default upload limit: `FILE_UPLOAD_SIZE_LIMIT=50` (MB), which Laravel checks
as 50,000 KiB."""

MAX_REDIRECTS = 3

CONNECT_TRY_S = 5.0
"""The longest one address may take to connect, TCP and TLS together, while another is left to
try; at most half of the time left, so that the later addresses get a share. httpcore2 applies
its connect timeout to the TCP connect and to the TLS handshake each, so for `https` each gets
half; plain `http` has no handshake, and its TCP connect gets all of it."""

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

Resolver = Callable[[str, int], Awaitable[Sequence[str]]]
"""Resolves a host name and port to IP addresses, as text, in the order to try them."""

TransportFactory = Callable[[], httpx2.AsyncBaseTransport]
"""Makes the transport for one request; `fetch_image` closes it after the request. It must
return a new transport on every call: one handed out to several fetches is closed by the first
to finish, and the others fail."""

_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_PORTS = frozenset({None, 80, 443})
"""The ports a URL may name; `None` is the scheme's own (httpx2 drops a default port)."""
_SNIFF_BYTES = 12
_MAX_STEM_CHARS = 100

_IPV4_IN_IPV6 = (
    (ipaddress.IPv6Network("::ffff:0:0/96"), "an IPv4-mapped IPv6 address"),
    (ipaddress.IPv6Network("::/96"), "an IPv4-compatible IPv6 address"),
    (ipaddress.IPv6Network("2002::/16"), "a 6to4 address"),
    (ipaddress.IPv6Network("2001::/32"), "a Teredo address"),
    (ipaddress.IPv6Network("64:ff9b:1::/48"), "a local-use NAT64 address"),
)
"""IPv6 ranges whose addresses carry an IPv4 address that traffic may be passed on to."""

_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")
"""The well-known NAT64 prefix: the address stands for the IPv4 address in its last 32 bits."""

_NOT_PUBLIC: tuple[tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, str], ...] = (
    (ipaddress.IPv4Network("100.64.0.0/10"), "a shared (carrier-grade NAT) address"),
    (ipaddress.IPv4Network("192.0.0.0/24"), "an IETF protocol assignment address"),
    (ipaddress.IPv6Network("fc00::/7"), "a unique local address"),
    (ipaddress.IPv6Network("fec0::/10"), "a site-local address"),
    (ipaddress.IPv6Network("3fff::/20"), "a documentation address"),
)
"""Ranges the `ipaddress` flags miss or, on some Python versions, call global."""


@dataclass(frozen=True)
class FetchedFile:
    """An image fetched from a URL."""

    content: bytes = field(repr=False)
    mime_type: str
    """`image/jpeg`, `image/png`, `image/gif`, `image/webp` or `image/avif`, by magic bytes."""
    filename: str
    """The last segment of the final URL's path, with the extension of the image's type."""


class FetchError(Exception):
    """A URL was refused or could not be fetched. The message says why and is safe to show."""


@dataclass(frozen=True)
class ImageType:
    """An image type BookStack takes, as `sniff_image` tells it by magic bytes."""

    mime_type: str
    extensions: tuple[str, ...]
    """BookStack's extensions for the type; the first is the one added to a filename."""


_JPEG = ImageType("image/jpeg", ("jpg", "jpeg"))
_PNG = ImageType("image/png", ("png",))
_GIF = ImageType("image/gif", ("gif",))
_WEBP = ImageType("image/webp", ("webp",))
_AVIF = ImageType("image/avif", ("avif",))

IMAGE_TYPES = "JPEG, PNG, GIF, WebP or AVIF"
"""The image types `sniff_image` knows, for messages."""


def require_url_fetch(settings: Settings) -> None:
    """Raise `FetchError` when `BOOKSTACK_MCP_URL_FETCH` is off. Call it before `fetch_image`."""
    if not settings.url_fetch:
        raise FetchError(
            "Fetching images from URLs is turned off on this server (BOOKSTACK_MCP_URL_FETCH)."
        )


async def resolve(host: str, port: int) -> list[str]:
    """The addresses `getaddrinfo` gives for `host`, run in a thread. Raises `OSError`."""
    infos = await asyncio.to_thread(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def public_address_problem(address: IPAddress) -> str | None:
    """What makes `address` not public, such as `"a loopback address"`; `None` if it is.

    The IPv6 forms that carry an IPv4 address are named as such first (`::` and `::1` aside),
    since Python versions differ on whether, say, `::ffff:127.0.0.1` is a loopback address.
    """
    if isinstance(address, ipaddress.IPv6Address):
        if address.scope_id:
            return "an IPv6 address with a zone ID"
        if address in _NAT64:
            problem = public_address_problem(ipaddress.IPv4Address(int(address) & 0xFFFF_FFFF))
            return None if problem is None else f"a NAT64 address of {problem}"
        if int(address) > 1:
            for network, problem in _IPV4_IN_IPV6:
                if address in network:
                    return problem
    if address.is_unspecified:
        return "an unspecified address"
    if address.is_loopback:
        return "a loopback address"
    if address.is_link_local:
        return "a link-local address"
    if address.is_multicast:
        return "a multicast address"
    for block, problem in _NOT_PUBLIC:
        if address.version == block.version and address in block:
            return problem
    if address.is_reserved:
        return "a reserved address"
    if address.is_private:
        return "a private address"
    if not address.is_global:
        return "an address that is not globally reachable"
    return None


async def fetch_image(
    url: str,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    timeout_s: float = 30,
    resolver: Resolver = resolve,
    transport_factory: TransportFactory | None = None,
) -> FetchedFile:
    """Fetch the image at a public `http` or `https` URL; see the module docstring for the rules.

    `timeout_s` bounds the whole fetch, redirects included. `resolver` and `transport_factory`
    exist for tests. Each request gets a new transport, by default `httpx2.AsyncHTTPTransport()`,
    closed after it, so that no connection is ever reused: a connection is pooled by address,
    and its certificate was checked for one host name only. A `transport_factory` must
    therefore return a new transport on every call, never a shared one. Raises `FetchError`.
    """
    if max_bytes < 1:
        raise ValueError("max_bytes must be at least 1")
    if timeout_s <= 0:
        raise ValueError("timeout_s must be positive")
    deadline = asyncio.get_running_loop().time() + timeout_s
    try:
        async with asyncio.timeout_at(deadline):
            return await _fetch(
                url, max_bytes, deadline, resolver, transport_factory or httpx2.AsyncHTTPTransport
            )
    except TimeoutError:
        raise FetchError(f"Fetching the image took longer than {timeout_s:g} seconds.") from None


async def _fetch(
    text: str,
    max_bytes: int,
    deadline: float,
    resolver: Resolver,
    transport_factory: TransportFactory,
) -> FetchedFile:
    url = _parse(text, "Refused the URL")
    redirects = 0
    while True:
        addresses = await _public_addresses(url, resolver, redirects)
        async with _open(url, addresses, transport_factory, deadline) as response:
            if response.status_code in _REDIRECTS:
                if redirects == MAX_REDIRECTS:
                    raise FetchError(
                        f"Stopped after {MAX_REDIRECTS} redirects: {_host(url)} redirects again."
                    )
                url = _redirect_target(url, response)
                redirects += 1
                continue
            if not 200 <= response.status_code < 300:
                raise FetchError(
                    f"{_host(url)} answered HTTP {response.status_code}; check the URL."
                )
            content, kind = await _read_image(response, url, max_bytes)
            return FetchedFile(content, kind.mime_type, _filename(url, kind))


def _host(url: httpx2.URL) -> str:
    """The URL's host as sent: lower case, an international name in its `xn--` form."""
    return url.raw_host.decode("ascii")


def _parse(text: str, refused: str) -> httpx2.URL:
    try:
        url = httpx2.URL(text.strip())
    except (httpx2.InvalidURL, TypeError, ValueError):
        raise FetchError(f"{refused}: it is not a valid URL.") from None
    if url.scheme not in ("http", "https"):
        raise FetchError(f"{refused}: only http and https URLs can be fetched.")
    if url.userinfo:
        raise FetchError(f"{refused}: it holds a user name or password.")
    if not url.raw_host:
        raise FetchError(f"{refused}: it has no host.")
    if url.port not in _PORTS:
        raise FetchError(f"{refused}: it names port {url.port}; only 80 and 443 are allowed.")
    return url


def _redirect_target(url: httpx2.URL, response: httpx2.Response) -> httpx2.URL:
    refused = f"Refused a redirect from {_host(url)}"
    location = response.headers.get("location")
    if not location:
        raise FetchError(f"{refused}: it names no target (no Location header).")
    try:
        target = url.join(location)
    except (httpx2.InvalidURL, TypeError, ValueError):
        raise FetchError(f"{refused}: its target is not a valid URL.") from None
    target = _parse(str(target), refused)
    if url.scheme == "https" and target.scheme == "http":
        raise FetchError(f"{refused}: it leads from https to plain http.")
    return target


async def _public_addresses(url: httpx2.URL, resolver: Resolver, redirects: int) -> list[IPAddress]:
    """Every address the URL's host resolves to, if all are public; else `FetchError`."""
    host = _host(url)
    refused = "Refused a redirect" if redirects else "Refused the URL"
    try:
        literal: IPAddress | None = ipaddress.ip_address(host)
    except ValueError:
        literal = None  # a name, not an address
    if literal is not None:
        _check(f"{refused}: {host} is", literal)
        return [literal]
    port = url.port or (443 if url.scheme == "https" else 80)
    try:
        found = await resolver(host, port)
        addresses = [ipaddress.ip_address(text) for text in found]
    except (OSError, UnicodeError, ValueError):
        raise FetchError(f"Could not resolve {host}.") from None
    if not addresses:
        raise FetchError(f"Could not resolve {host}.")
    for address in addresses:
        _check(f"{refused}: {host} resolves to", address)
    return addresses


def _check(context: str, address: IPAddress) -> None:
    problem = public_address_problem(address)
    if problem is not None:
        raise FetchError(f"{context} {problem}; only public addresses can be fetched.")


@asynccontextmanager
async def _open(
    url: httpx2.URL,
    addresses: Sequence[IPAddress],
    transport_factory: TransportFactory,
    deadline: float,
) -> AsyncIterator[httpx2.Response]:
    """Send a GET for `url` to the first of `addresses` that takes the connection."""
    transport = transport_factory()
    try:
        response = await _send(transport, url, addresses, deadline)
        try:
            yield response
        finally:
            await response.aclose()
    except httpx2.TimeoutException:
        raise FetchError(f"{_host(url)} did not answer in time.") from None
    except httpx2.TransportError as exc:
        if _tls_verify_failed(exc):
            raise FetchError(
                f"The TLS certificate of {_host(url)} could not be verified."
            ) from None
        raise FetchError(f"Could not fetch from {_host(url)} ({type(exc).__name__}).") from None
    finally:
        await transport.aclose()


async def _send(
    transport: httpx2.AsyncBaseTransport,
    url: httpx2.URL,
    addresses: Sequence[IPAddress],
    deadline: float,
) -> httpx2.Response:
    """Try the addresses in turn until one connects. Only a failed or timed-out connection moves
    on to the next; any other error ends the request."""
    host = _host(url)
    headers = {
        "Host": url.netloc.decode("ascii"),
        "User-Agent": f"bookstack-mcp/{__version__}",
        "Accept": "image/avif,image/webp,image/png,image/jpeg,image/gif",
        "Accept-Encoding": "identity",
        "Connection": "close",  # never reused, even by a transport that outlives the request
    }
    loop = asyncio.get_running_loop()
    for index, address in enumerate(addresses):
        left = max(deadline - loop.time(), 0.001)
        last = index == len(addresses) - 1
        timeouts = dict.fromkeys(("connect", "read", "write", "pool"), left)
        if not last:  # for https halved: httpcore2 gives TCP and TLS this each
            cap = min(CONNECT_TRY_S, left / 2)
            timeouts["connect"] = cap / 2 if url.scheme == "https" else cap
        extensions: dict[str, object] = {"timeout": timeouts}
        if url.scheme == "https":
            extensions["sni_hostname"] = host
        request = httpx2.Request(
            "GET",
            url.copy_with(host=str(address), fragment=None),
            headers=headers,
            extensions=extensions,
        )
        try:
            response = await transport.handle_async_request(request)
        except (httpx2.ConnectError, httpx2.ConnectTimeout):
            if last:
                raise
            continue  # try the next checked address, as for a host with IPv4 and IPv6
        response.request = request
        return response
    raise FetchError(f"Could not resolve {host}.")  # no address: refused before this


def _tls_verify_failed(exc: BaseException) -> bool:
    """Whether a certificate check failed somewhere in the exception's chain."""
    seen: BaseException | None = exc
    for _ in range(8):
        if seen is None:
            break
        if isinstance(seen, ssl.SSLCertVerificationError):
            return True
        seen = seen.__cause__ or seen.__context__
    return False


async def _read_image(
    response: httpx2.Response, url: httpx2.URL, max_bytes: int
) -> tuple[bytes, ImageType]:
    refused = f"Refused the response from {_host(url)}"
    too_large = f"{refused}: it is larger than {max_bytes} bytes."
    declared = response.headers.get("content-length", "").strip()
    if declared.isdigit() and int(declared) > max_bytes:
        raise FetchError(too_large)
    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    if encoding not in ("", "identity"):
        raise FetchError(f"{refused}: it came compressed, though none was asked for.")
    not_image = f"{refused}: it is not a {IMAGE_TYPES} image (judged by its first bytes)."
    # One growing buffer, not a list of chunks: a chunked body may come a byte per chunk, and
    # `getvalue()` hands over the buffer without copying it.
    body = io.BytesIO()
    head = b""
    kind: ImageType | None = None
    async for chunk in response.aiter_bytes():
        if body.tell() + len(chunk) > max_bytes:
            raise FetchError(too_large)
        body.write(chunk)
        if kind is None:
            head += chunk[: _SNIFF_BYTES - len(head)]
            if len(head) == _SNIFF_BYTES:
                kind = sniff_image(head)
                if kind is None:
                    raise FetchError(not_image)
    kind = kind or sniff_image(head)  # a body shorter than the sniffed bytes is all in `head`
    if kind is None:
        raise FetchError(not_image)
    return body.getvalue(), kind


def sniff_image(head: bytes) -> ImageType | None:
    """The image type by magic bytes, from at least the first 12 bytes when there are; `None`
    for anything but JPEG, PNG, GIF, WebP and AVIF."""
    if head.startswith(b"\xff\xd8\xff"):
        return _JPEG
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return _PNG
    if head.startswith((b"GIF87a", b"GIF89a")):
        return _GIF
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return _WEBP
    if head[4:8] == b"ftyp" and head[8:12] in (b"avif", b"avis"):
        return _AVIF  # an ISO BMFF file whose major brand is AVIF, as libmagic tells it
    return None


def _filename(url: httpx2.URL, kind: ImageType) -> str:
    """The last path segment, with the type's extension in place of any other; else `image.<ext>`.

    BookStack refuses an image whose file name does not end in one of its image extensions,
    and the type's own extension keeps the stored file's name true to its content.
    """
    segment = url.path.rsplit("/", 1)[-1]
    segment = "".join(c for c in segment if c.isprintable() and c not in "\\/")
    stem, dot, extension = segment.rpartition(".")
    if not dot:
        stem, extension = segment, ""
    stem = stem.strip(" .")
    if stem and extension.lower() in kind.extensions and len(stem) <= _MAX_STEM_CHARS:
        return f"{stem}.{extension}"
    stem = stem[:_MAX_STEM_CHARS].strip(" .") or "image"
    return f"{stem}.{kind.extensions[0]}"
