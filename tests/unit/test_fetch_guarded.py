"""The SSRF-guarded URL fetcher, with a fake resolver and transport (no real network)."""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import itertools
import socket
import tracemalloc
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from typing import Any

import httpx2
import pytest

from bookstack_mcp.config import Settings
from bookstack_mcp.fetch import guarded
from bookstack_mcp.fetch.guarded import (
    DEFAULT_MAX_BYTES,
    FetchedFile,
    FetchError,
    fetch_image,
    public_address_problem,
    require_url_fetch,
    resolve,
)
from bookstack_mcp.tools import to_tool_error

PUBLIC = "93.184.215.14"
PUBLIC_2 = "8.8.8.8"
PUBLIC_V6 = "2606:4700:4700::1111"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + bytes(20)
HTML = b"<!doctype html><html><body>secret intranet page</body></html>"


class FakeResolver:
    """Answers from a table of host to addresses; a callable answer is called per lookup."""

    def __init__(self, answers: dict[str, Sequence[str] | Callable[[], Sequence[str]]]):
        self.answers = answers
        self.calls: list[tuple[str, int]] = []

    async def __call__(self, host: str, port: int) -> Sequence[str]:
        self.calls.append((host, port))
        answer = self.answers.get(host)
        if answer is None:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return answer() if callable(answer) else answer


class Body(httpx2.AsyncByteStream):
    """A streamed response body that counts the chunks it gave out."""

    def __init__(self, chunks: Iterable[bytes]) -> None:
        self._chunks = chunks
        self.sent = 0
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            self.sent += 1
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


Handler = Callable[[httpx2.Request], httpx2.Response | Awaitable[httpx2.Response]]


class FakeTransport(httpx2.AsyncBaseTransport):
    """Records every request and answers it with `handler`.

    Pass it as `transport_factory`: each call stands for a new transport, and `opened` and
    `closed` count them.
    """

    def __init__(self, handler: Handler) -> None:
        self.handler = handler
        self.requests: list[httpx2.Request] = []
        self.opened = 0
        self.closed = 0

    def __call__(self) -> FakeTransport:
        self.opened += 1
        return self

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        response = self.handler(request)
        return await response if inspect.isawaitable(response) else response

    async def aclose(self) -> None:
        self.closed += 1


def png(_: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(200, headers={"Content-Type": "image/png"}, stream=Body([PNG]))


def redirect(location: str) -> httpx2.Response:
    return httpx2.Response(302, headers={"Location": location})


async def refused(url: str, **kwargs: Any) -> str:
    with pytest.raises(FetchError) as info:
        await fetch_image(url, **kwargs)
    return str(info.value)


# -- refused URLs ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "problem"),
    [
        ("http://127.0.0.1", "127.0.0.1 is a loopback address"),
        ("http://10.0.0.5", "10.0.0.5 is a private address"),
        ("http://169.254.169.254/latest/meta-data/", "169.254.169.254 is a link-local address"),
        ("http://[::1]", "::1 is a loopback address"),
        ("http://[::ffff:10.0.0.1]", "::ffff:10.0.0.1 is an IPv4-mapped IPv6 address"),
        ("https://100.64.0.1/a.png", "100.64.0.1 is a shared (carrier-grade NAT) address"),
        ("http://[fd00::1]/", "fd00::1 is a unique local address"),
        ("http://0.0.0.0/", "0.0.0.0 is an unspecified address"),
    ],
)
async def test_address_in_url_refused(url: str, problem: str) -> None:
    resolver = FakeResolver({})
    transport = FakeTransport(png)
    message = await refused(url, resolver=resolver, transport_factory=transport)
    assert message == f"Refused the URL: {problem}; only public addresses can be fetched."
    assert resolver.calls == []
    assert transport.requests == []


async def test_localhost_refused() -> None:
    resolver = FakeResolver({"localhost": ["127.0.0.1", "::1"]})
    transport = FakeTransport(png)
    message = await refused(
        "http://localhost/cat.png", resolver=resolver, transport_factory=transport
    )
    assert "localhost resolves to a loopback address" in message
    assert resolver.calls == [("localhost", 80)]
    assert transport.requests == []


async def test_localhost_refused_with_the_system_resolver() -> None:
    assert all(
        public_address_problem(ipaddress.ip_address(a)) for a in await resolve("localhost", 80)
    )
    transport = FakeTransport(png)
    message = await refused("http://localhost/cat.png", transport_factory=transport)
    assert "localhost resolves to a loopback address" in message
    assert transport.requests == []


async def test_host_with_a_public_and_a_private_address_refused() -> None:
    resolver = FakeResolver({"mixed.example": [PUBLIC, "10.0.0.5"]})
    transport = FakeTransport(png)
    message = await refused(
        "https://mixed.example/cat.png", resolver=resolver, transport_factory=transport
    )
    assert "mixed.example resolves to a private address" in message
    assert transport.requests == []


@pytest.mark.parametrize(
    "url",
    ["ftp://img.example/cat.png", "file:///etc/passwd", "gopher://img.example/", "img.example"],
)
async def test_scheme_other_than_http_refused(url: str) -> None:
    resolver = FakeResolver({"img.example": [PUBLIC]})
    transport = FakeTransport(png)
    message = await refused(url, resolver=resolver, transport_factory=transport)
    assert message == "Refused the URL: only http and https URLs can be fetched."
    assert resolver.calls == []
    assert transport.requests == []


@pytest.mark.parametrize(
    ("url", "problem"),
    [
        ("http://user:pw@img.example/cat.png", "it holds a user name or password"),
        ("http://user@img.example/cat.png", "it holds a user name or password"),
        ("http://img.example\\@10.0.0.5/", "it holds a user name or password"),
        ("http:///cat.png", "it has no host"),
        ("http://img.example:8080/cat.png", "it names port 8080; only 80 and 443 are allowed"),
        ("https://img.example:8443/cat.png", "it names port 8443; only 80 and 443 are allowed"),
        ("https://img.example:22/", "it names port 22; only 80 and 443 are allowed"),
        ("http://img.example:99999/cat.png", "it names port 99999; only 80 and 443 are allowed"),
        ("http://[::1/", "it is not a valid URL"),
    ],
)
async def test_malformed_url_refused(url: str, problem: str) -> None:
    resolver = FakeResolver({"img.example": [PUBLIC]})
    transport = FakeTransport(png)
    assert await refused(url, resolver=resolver, transport_factory=transport) == (
        f"Refused the URL: {problem}."
    )
    assert transport.requests == []


async def test_empty_resolution_refused() -> None:
    transport = FakeTransport(png)
    message = await refused(
        "http://img.example/",
        resolver=FakeResolver({"img.example": []}),
        transport_factory=transport,
    )
    assert message == "Could not resolve img.example."
    assert transport.opened == 0


def _addrinfo(*addresses: str) -> list[tuple[Any, ...]]:
    return [
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (a, 443, 0, 0))
        if ":" in a
        else (socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 443))
        for a in addresses
    ]


async def test_system_resolver_gives_every_address_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, ...]] = []

    def getaddrinfo(*args: Any, **kwargs: Any) -> list[tuple[Any, ...]]:
        calls.append((*args, kwargs))
        return _addrinfo(PUBLIC_V6, PUBLIC, PUBLIC, PUBLIC_2)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    assert await resolve("img.example", 443) == [PUBLIC_V6, PUBLIC, PUBLIC_2]
    assert calls == [("img.example", 443, {"type": socket.SOCK_STREAM})]


async def test_system_resolver_every_address_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: _addrinfo(PUBLIC, "10.0.0.5"))
    transport = FakeTransport(png)
    message = await refused("https://img.example/cat.png", transport_factory=transport)
    assert "img.example resolves to a private address" in message
    assert transport.requests == []


async def test_unresolvable_host_refused() -> None:
    message = await refused("http://nowhere.example/", resolver=FakeResolver({}))
    assert message == "Could not resolve nowhere.example."


@pytest.mark.parametrize(
    ("address", "problem"),
    [
        ("127.0.0.53", "a loopback address"),
        ("192.168.1.1", "a private address"),
        ("172.16.0.1", "a private address"),
        ("169.254.169.254", "a link-local address"),
        ("fe80::1", "a link-local address"),
        ("224.0.0.1", "a multicast address"),
        ("ff0e::1", "a multicast address"),
        ("240.0.0.1", "a reserved address"),
        ("255.255.255.255", "a reserved address"),
        ("0.0.0.0", "an unspecified address"),  # noqa: S104 - an address to check, not to bind
        ("::", "an unspecified address"),
        ("100.127.255.254", "a shared (carrier-grade NAT) address"),
        ("fc00::1", "a unique local address"),
        ("fec0::1", "a site-local address"),
        ("192.0.2.1", "a private address"),  # documentation
        ("2001:db8::1", "a private address"),  # documentation
        ("::ffff:127.0.0.1", "an IPv4-mapped IPv6 address"),
        ("::ffff:169.254.169.254", "an IPv4-mapped IPv6 address"),
        ("::1", "a loopback address"),
        ("100::1", "a reserved address"),  # discard-only
        ("::ffff:8.8.8.8", "an IPv4-mapped IPv6 address"),
        ("::8.8.8.8", "an IPv4-compatible IPv6 address"),
        ("::10.0.0.1", "an IPv4-compatible IPv6 address"),
        ("2002:a00:1::1", "a 6to4 address"),
        ("2002:808:808::1", "a 6to4 address"),
        ("2001:0:4136:e378:8000:63bf:3fff:fdd2", "a Teredo address"),
        ("64:ff9b::808:808", None),  # the well-known NAT64 prefix, for a public IPv4 address
        ("64:ff9b::a00:1", "a NAT64 address of a private address"),
        ("64:ff9b::7f00:1", "a NAT64 address of a loopback address"),
        ("64:ff9b::a9fe:a9fe", "a NAT64 address of a link-local address"),
        ("64:ff9b::6440:1", "a NAT64 address of a shared (carrier-grade NAT) address"),
        ("64:ff9b:1::a00:1", "a local-use NAT64 address"),
        ("64:ff9b:1::808:808", "a local-use NAT64 address"),
        ("192.0.0.1", "an IETF protocol assignment address"),
        ("192.0.0.9", "an IETF protocol assignment address"),  # global on Python 3.12.4+
        ("192.0.0.10", "an IETF protocol assignment address"),
        ("3fff::1", "a documentation address"),
        ("3fff:fff:ffff::1", "a documentation address"),
        ("2606:4700:4700::1111%eth0", "an IPv6 address with a zone ID"),
        (PUBLIC, None),
        (PUBLIC_2, None),
        (PUBLIC_V6, None),
    ],
)
def test_public_address_problem(address: str, problem: str | None) -> None:
    assert public_address_problem(ipaddress.ip_address(address)) == problem


async def test_ipv6_literal_with_a_zone_id_refused() -> None:
    transport = FakeTransport(png)
    message = await refused(
        "http://[2606:4700:4700::1111%25eth0]/cat.png",
        resolver=FakeResolver({}),
        transport_factory=transport,
    )
    assert message == (
        "Refused the URL: 2606:4700:4700::1111%25eth0 is an IPv6 address with a zone ID; "
        "only public addresses can be fetched."
    )
    assert transport.requests == []


# -- allowed ---------------------------------------------------------------------------


async def test_png_from_a_public_address() -> None:
    resolver = FakeResolver({"img.example": [PUBLIC]})
    transport = FakeTransport(png)
    fetched = await fetch_image(
        "https://img.example/pics/cat.png?size=large#top",
        resolver=resolver,
        transport_factory=transport,
    )
    assert fetched == FetchedFile(PNG, "image/png", "cat.png")
    assert resolver.calls == [("img.example", 443)]
    [request] = transport.requests
    assert str(request.url) == f"https://{PUBLIC}/pics/cat.png?size=large"
    assert request.headers["Host"] == "img.example"
    assert request.extensions["sni_hostname"] == "img.example"
    assert request.headers["Accept-Encoding"] == "identity"
    assert request.headers["Connection"] == "close"


async def test_requests_carry_no_credentials_or_cookies_even_after_a_redirect() -> None:
    """The fetcher sends its own fixed headers only: never the BookStack token, and no cookie
    a host it was sent to sets for the next one."""
    resolver = FakeResolver({"a.example": [PUBLIC], "b.example": [PUBLIC_2]})

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.headers["Host"] == "a.example":
            return httpx2.Response(
                302,
                headers={"Location": "https://b.example/cat.png", "Set-Cookie": "session=abc"},
            )
        return png(request)

    transport = FakeTransport(handler)
    await fetch_image("https://a.example/start", resolver=resolver, transport_factory=transport)
    assert [set(request.headers) for request in transport.requests] == [
        {"host", "user-agent", "accept", "accept-encoding", "connection"}
    ] * 2


async def test_connection_pinned_for_an_international_name() -> None:
    resolver = FakeResolver({"xn--bcher-kva.example": [PUBLIC_V6]})
    transport = FakeTransport(png)
    await fetch_image(
        "https://bücher.example:443/cat.png", resolver=resolver, transport_factory=transport
    )
    assert resolver.calls == [("xn--bcher-kva.example", 443)]
    [request] = transport.requests
    assert str(request.url) == f"https://[{PUBLIC_V6}]/cat.png"
    assert request.headers["Host"] == "xn--bcher-kva.example"
    assert request.extensions["sni_hostname"] == "xn--bcher-kva.example"


async def test_the_other_allowed_port_kept() -> None:
    resolver = FakeResolver({"img.example": [PUBLIC]})
    transport = FakeTransport(png)
    await fetch_image(
        "http://img.example:443/cat.png", resolver=resolver, transport_factory=transport
    )
    assert resolver.calls == [("img.example", 443)]
    [request] = transport.requests
    assert str(request.url) == f"http://{PUBLIC}:443/cat.png"
    assert request.headers["Host"] == "img.example:443"


async def test_nat64_address_of_a_public_ipv4_address_allowed() -> None:
    # On an IPv6-only network, DNS64 gives an IPv4-only host such addresses.
    resolver = FakeResolver({"img.example": ["64:ff9b::5db8:d70e"]})  # 93.184.215.14
    transport = FakeTransport(png)
    await fetch_image("https://img.example/cat.png", resolver=resolver, transport_factory=transport)
    [request] = transport.requests
    assert str(request.url) == "https://[64:ff9b::5db8:d70e]/cat.png"
    assert request.extensions["sni_hostname"] == "img.example"


async def test_nat64_address_of_a_private_ipv4_address_refused() -> None:
    resolver = FakeResolver({"img.example": ["64:ff9b::a9fe:a9fe"]})  # 169.254.169.254
    message = await refused("https://img.example/cat.png", resolver=resolver)
    assert "img.example resolves to a NAT64 address of a link-local address" in message


async def test_plain_http_sends_no_server_name() -> None:
    transport = FakeTransport(png)
    resolver = FakeResolver({"img.example": [PUBLIC]})
    await fetch_image("http://img.example/cat.png", resolver=resolver, transport_factory=transport)
    [request] = transport.requests
    assert str(request.url) == f"http://{PUBLIC}/cat.png"
    assert request.headers["Host"] == "img.example"
    assert "sni_hostname" not in request.extensions


async def test_dns_rebinding_connects_to_the_checked_address() -> None:
    answers = iter([[PUBLIC]])
    resolver = FakeResolver({"rebind.example": lambda: next(answers, ["127.0.0.1"])})
    transport = FakeTransport(png)
    fetched = await fetch_image(
        "https://rebind.example/cat.png", resolver=resolver, transport_factory=transport
    )
    assert fetched.content == PNG
    assert len(resolver.calls) == 1
    [request] = transport.requests
    assert request.url.host == PUBLIC
    assert request.headers["Host"] == "rebind.example"
    # A later lookup gives the private address: it is never used for the request.
    assert await resolver("rebind.example", 443) == ["127.0.0.1"]


async def test_dns_rebinding_on_a_redirect_to_the_same_host_refused() -> None:
    answers = iter([[PUBLIC]])
    resolver = FakeResolver({"rebind.example": lambda: next(answers, ["127.0.0.1"])})
    transport = FakeTransport(lambda request: redirect("/other.png"))
    message = await refused(
        "https://rebind.example/cat.png", resolver=resolver, transport_factory=transport
    )
    assert message == (
        "Refused a redirect: rebind.example resolves to a loopback address; "
        "only public addresses can be fetched."
    )
    assert len(transport.requests) == 1


async def test_next_checked_address_tried_when_the_first_does_not_connect() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == PUBLIC_V6:
            raise httpx2.ConnectError("Network is unreachable")
        return png(request)

    resolver = FakeResolver({"img.example": [PUBLIC_V6, PUBLIC]})
    transport = FakeTransport(handler)
    await fetch_image("https://img.example/cat.png", resolver=resolver, transport_factory=transport)
    assert [r.url.host for r in transport.requests] == [PUBLIC_V6, PUBLIC]


async def test_connect_failure_on_every_address() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("Connection refused")

    resolver = FakeResolver({"img.example": [PUBLIC, PUBLIC_2]})
    transport = FakeTransport(handler)
    message = await refused(
        "https://img.example/cat.png", resolver=resolver, transport_factory=transport
    )
    assert message == "Could not fetch from img.example (ConnectError)."
    assert len(transport.requests) == 2


async def test_first_address_stalling_on_connect_falls_back_in_time() -> None:
    async def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == PUBLIC_V6:  # blackholed, as IPv6 often is
            await asyncio.sleep(request.extensions["timeout"]["connect"])
            raise httpx2.ConnectTimeout("timed out")
        return png(request)

    resolver = FakeResolver({"img.example": [PUBLIC_V6, PUBLIC]})
    transport = FakeTransport(handler)
    fetched = await fetch_image(
        "https://img.example/cat.png", timeout_s=0.5, resolver=resolver, transport_factory=transport
    )
    assert fetched.content == PNG
    first, second = transport.requests
    assert first.url.host == PUBLIC_V6
    assert first.extensions["timeout"]["connect"] <= 0.25  # half of the time left at most
    assert second.url.host == PUBLIC


@pytest.mark.parametrize(
    ("scheme", "connect"),
    [
        ("https", 2.5),  # 5 s each, half for the TCP connect and half for the TLS handshake
        ("http", 5.0),  # 5 s each, all for the TCP connect
    ],
)
async def test_connect_time_kept_for_later_addresses(scheme: str, connect: float) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host != PUBLIC:
            raise httpx2.ConnectError("Network is unreachable")
        return png(request)

    resolver = FakeResolver({"img.example": [PUBLIC_V6, PUBLIC_2, PUBLIC]})
    transport = FakeTransport(handler)
    await fetch_image(
        f"{scheme}://img.example/cat.png", resolver=resolver, transport_factory=transport
    )
    timeouts = [r.extensions["timeout"] for r in transport.requests]
    assert [t["connect"] for t in timeouts[:2]] == [connect, connect]
    assert all(t["read"] > 29 for t in timeouts)
    assert timeouts[2]["connect"] > 29  # the last address may take all that is left


async def test_connect_cap_covers_tcp_and_tls_together(monkeypatch: pytest.MonkeyPatch) -> None:
    # httpcore2 gives the TCP connect and the TLS handshake the connect timeout each: a TCP
    # connect just within it, then a stalled handshake, must still leave the address in time.
    monkeypatch.setattr(guarded, "CONNECT_TRY_S", 0.4)
    loop = asyncio.get_running_loop()
    started: list[float] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        started.append(loop.time())
        if request.url.host == PUBLIC_V6:
            connect = request.extensions["timeout"]["connect"]
            await asyncio.sleep(connect * 0.8)  # TCP
            await asyncio.sleep(connect)  # TLS, stalled
            raise httpx2.ConnectTimeout("timed out")
        return png(request)

    resolver = FakeResolver({"img.example": [PUBLIC_V6, PUBLIC]})
    transport = FakeTransport(handler)
    await fetch_image("https://img.example/cat.png", resolver=resolver, transport_factory=transport)
    assert [r.url.host for r in transport.requests] == [PUBLIC_V6, PUBLIC]
    assert started[1] - started[0] < 0.5  # 0.36 s here; 0.72 s with the cap for each phase


async def test_time_left_recomputed_for_each_address() -> None:
    async def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == PUBLIC_V6:
            await asyncio.sleep(0.3)
            raise httpx2.ConnectError("Network is unreachable")
        return png(request)

    resolver = FakeResolver({"img.example": [PUBLIC_V6, PUBLIC]})
    transport = FakeTransport(handler)
    await fetch_image(
        "https://img.example/cat.png", timeout_s=5, resolver=resolver, transport_factory=transport
    )
    first, second = (r.extensions["timeout"] for r in transport.requests)
    assert first["read"] > 4.9
    assert second["read"] < 4.75  # what is left after the first address's 0.3 s
    assert second["connect"] == second["read"]  # the last address may take all that is left


async def test_connect_timeout_on_every_address() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectTimeout("timed out")

    resolver = FakeResolver({"img.example": [PUBLIC_V6, PUBLIC]})
    transport = FakeTransport(handler)
    message = await refused(
        "https://img.example/cat.png", resolver=resolver, transport_factory=transport
    )
    assert message == "img.example did not answer in time."
    assert len(transport.requests) == 2


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (httpx2.ReadError, "Could not fetch from img.example (ReadError)."),
        (httpx2.WriteError, "Could not fetch from img.example (WriteError)."),
        (httpx2.RemoteProtocolError, "Could not fetch from img.example (RemoteProtocolError)."),
        (httpx2.ReadTimeout, "img.example did not answer in time."),
        (httpx2.WriteTimeout, "img.example did not answer in time."),
        (httpx2.PoolTimeout, "img.example did not answer in time."),
    ],
)
async def test_no_other_address_tried_after_other_errors(
    error: type[httpx2.HTTPError], message: str
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise error("failed")

    resolver = FakeResolver({"img.example": [PUBLIC_V6, PUBLIC]})
    transport = FakeTransport(handler)
    assert (
        await refused("https://img.example/cat.png", resolver=resolver, transport_factory=transport)
        == message
    )
    assert len(transport.requests) == 1


# -- redirects -------------------------------------------------------------------------


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_redirect_statuses_followed(status: int) -> None:
    resolver = FakeResolver({"img.example": [PUBLIC]})

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/old":
            return httpx2.Response(status, headers={"Location": "/new.png"})
        return png(request)

    transport = FakeTransport(handler)
    fetched = await fetch_image(
        "https://img.example/old", resolver=resolver, transport_factory=transport
    )
    assert fetched.filename == "new.png"
    assert [r.url.path for r in transport.requests] == ["/old", "/new.png"]


@pytest.mark.parametrize("status", [300, 304, 305])
async def test_other_3xx_statuses_not_followed(status: int) -> None:
    resolver = FakeResolver({"img.example": [PUBLIC]})
    transport = FakeTransport(
        lambda request: httpx2.Response(status, headers={"Location": "/new.png"})
    )
    message = await refused(
        "https://img.example/old", resolver=resolver, transport_factory=transport
    )
    assert message == f"img.example answered HTTP {status}; check the URL."
    assert len(transport.requests) == 1


async def test_redirect_to_a_private_address_refused() -> None:
    resolver = FakeResolver({"img.example": [PUBLIC], "intranet.example": ["10.1.2.3"]})
    transport = FakeTransport(lambda request: redirect("https://intranet.example/admin"))
    message = await refused(
        "https://img.example/cat.png", resolver=resolver, transport_factory=transport
    )
    assert message == (
        "Refused a redirect: intranet.example resolves to a private address; "
        "only public addresses can be fetched."
    )
    assert len(transport.requests) == 1


async def test_redirect_to_a_private_address_literal_refused() -> None:
    resolver = FakeResolver({"img.example": [PUBLIC]})
    transport = FakeTransport(lambda request: redirect("https://169.254.169.254/latest/"))
    message = await refused(
        "https://img.example/cat.png", resolver=resolver, transport_factory=transport
    )
    assert "169.254.169.254 is a link-local address" in message
    assert len(transport.requests) == 1


@pytest.mark.parametrize(
    "location", ["ftp://img.example/cat.png", "file:///etc/passwd", "javascript:alert(1)"]
)
async def test_redirect_to_another_scheme_refused(location: str) -> None:
    resolver = FakeResolver({"img.example": [PUBLIC]})
    transport = FakeTransport(lambda request: redirect(location))
    message = await refused(
        "https://img.example/cat.png", resolver=resolver, transport_factory=transport
    )
    assert message == (
        "Refused a redirect from img.example: only http and https URLs can be fetched."
    )
    assert len(transport.requests) == 1


async def test_redirect_to_another_port_refused() -> None:
    resolver = FakeResolver({"img.example": [PUBLIC]})
    transport = FakeTransport(lambda request: redirect("https://img.example:8443/cat.png"))
    message = await refused(
        "https://img.example/cat.png", resolver=resolver, transport_factory=transport
    )
    assert message == (
        "Refused a redirect from img.example: it names port 8443; only 80 and 443 are allowed."
    )
    assert len(transport.requests) == 1


async def test_redirect_from_https_to_http_refused() -> None:
    resolver = FakeResolver({"img.example": [PUBLIC], "cdn.example": [PUBLIC_2]})
    transport = FakeTransport(lambda request: redirect("http://cdn.example/cat.png"))
    message = await refused(
        "https://img.example/cat.png", resolver=resolver, transport_factory=transport
    )
    assert message == "Refused a redirect from img.example: it leads from https to plain http."
    assert len(transport.requests) == 1
    assert resolver.calls == [("img.example", 443)]


async def test_redirect_from_http_to_https_followed() -> None:
    resolver = FakeResolver({"img.example": [PUBLIC]})

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.scheme == "http":
            return redirect("https://img.example/cat.png")
        return png(request)

    transport = FakeTransport(handler)
    await fetch_image("http://img.example/cat.png", resolver=resolver, transport_factory=transport)
    assert [str(r.url) for r in transport.requests] == [
        f"http://{PUBLIC}/cat.png",
        f"https://{PUBLIC}/cat.png",
    ]


async def test_redirect_without_location_refused() -> None:
    resolver = FakeResolver({"img.example": [PUBLIC]})
    transport = FakeTransport(lambda request: httpx2.Response(301))
    message = await refused(
        "https://img.example/cat.png", resolver=resolver, transport_factory=transport
    )
    assert (
        message == "Refused a redirect from img.example: it names no target (no Location header)."
    )


async def test_three_redirects_followed_and_each_checked() -> None:
    hosts = ["a.example", "b.example", "c.example", "d.example"]
    resolver = FakeResolver(
        {
            "a.example": [PUBLIC],
            "b.example": [PUBLIC_2],
            "c.example": [PUBLIC_V6],
            "d.example": [PUBLIC],
        }
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        index = hosts.index(request.headers["Host"])
        if index < 3:
            return redirect(f"https://{hosts[index + 1]}/step{index + 1}/cat.png")
        return png(request)

    transport = FakeTransport(handler)
    fetched = await fetch_image(
        "https://a.example/start", resolver=resolver, transport_factory=transport
    )
    assert fetched.filename == "cat.png"
    assert [host for host, _ in resolver.calls] == hosts
    assert [r.headers["Host"] for r in transport.requests] == hosts
    assert [r.url.host for r in transport.requests] == [PUBLIC, PUBLIC_2, PUBLIC_V6, PUBLIC]


async def test_fourth_redirect_refused() -> None:
    resolver = FakeResolver({"img.example": [PUBLIC]})
    count = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal count
        count += 1
        return redirect(f"/hop{count}")

    transport = FakeTransport(handler)
    message = await refused(
        "https://img.example/hop0", resolver=resolver, transport_factory=transport
    )
    assert message == "Stopped after 3 redirects: img.example redirects again."
    assert [r.url.path for r in transport.requests] == ["/hop0", "/hop1", "/hop2", "/hop3"]


async def test_relative_redirect_resolved_against_the_host_name() -> None:
    resolver = FakeResolver({"img.example": [PUBLIC]})

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/a/b/start":
            return redirect("../c/cat.png")
        return png(request)

    transport = FakeTransport(handler)
    await fetch_image(
        "https://img.example/a/b/start", resolver=resolver, transport_factory=transport
    )
    second = transport.requests[1]
    assert str(second.url) == f"https://{PUBLIC}/a/c/cat.png"
    assert second.headers["Host"] == "img.example"
    assert second.extensions["sni_hostname"] == "img.example"


# -- the body --------------------------------------------------------------------------


async def test_60_mb_body_refused_while_streaming() -> None:
    mib = 1024 * 1024
    body = Body([PNG + bytes(mib - len(PNG))] + [bytes(mib)] * 59)
    resolver = FakeResolver({"img.example": [PUBLIC]})
    transport = FakeTransport(lambda request: httpx2.Response(200, stream=body))
    message = await refused(
        "https://img.example/big.png", resolver=resolver, transport_factory=transport
    )
    assert message == (
        f"Refused the response from img.example: it is larger than {DEFAULT_MAX_BYTES} bytes."
    )
    assert body.sent == DEFAULT_MAX_BYTES // mib + 1  # stopped at the first chunk past the limit
    assert body.closed


async def test_small_chunks_held_in_one_buffer() -> None:
    # A chunked body can come a byte or two per chunk: a list of the chunks would cost dozens
    # of bytes per byte of the body.
    count = 100_000
    chunks = (bytes((i & 0xFF, i >> 8 & 0xFF)) for i in range(count))  # distinct objects
    body = Body(itertools.chain([PNG], chunks))
    resolver = FakeResolver({"img.example": [PUBLIC]})
    transport = FakeTransport(lambda request: httpx2.Response(200, stream=body))
    tracemalloc.start()
    try:
        fetched = await fetch_image(
            "https://img.example/cat.png", resolver=resolver, transport_factory=transport
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    size = len(PNG) + 2 * count
    assert len(fetched.content) == size
    assert peak < 3 * size


async def test_body_over_the_declared_length_refused_before_reading() -> None:
    body = Body([PNG])
    resolver = FakeResolver({"img.example": [PUBLIC]})
    transport = FakeTransport(
        lambda request: httpx2.Response(
            200, headers={"Content-Length": str(60 * 1024 * 1024)}, stream=body
        )
    )
    message = await refused(
        "https://img.example/big.png", resolver=resolver, transport_factory=transport
    )
    assert "it is larger than" in message
    assert body.sent == 0


async def test_smaller_max_bytes() -> None:
    resolver = FakeResolver({"img.example": [PUBLIC]})
    message = await refused(
        "https://img.example/cat.png",
        max_bytes=10,
        resolver=resolver,
        transport_factory=FakeTransport(png),
    )
    assert message == "Refused the response from img.example: it is larger than 10 bytes."


async def test_streamed_body_of_max_bytes_fetched_and_one_byte_more_refused() -> None:
    # No Content-Length: the limit is checked while streaming.
    resolver = FakeResolver({"img.example": [PUBLIC]})
    at_limit = PNG + bytes(64 - len(PNG))
    fetched = await fetch_image(
        "https://img.example/cat.png",
        max_bytes=64,
        resolver=resolver,
        transport_factory=FakeTransport(lambda r: httpx2.Response(200, stream=Body([at_limit]))),
    )
    assert fetched.content == at_limit
    for chunks in ([at_limit + b"\x00"], [at_limit, b"\x00"]):
        message = await refused(
            "https://img.example/cat.png",
            max_bytes=64,
            resolver=resolver,
            transport_factory=FakeTransport(
                lambda r, c=chunks: httpx2.Response(200, stream=Body(c))
            ),
        )
        assert message == "Refused the response from img.example: it is larger than 64 bytes."


async def test_html_served_as_png_refused_without_echoing_it() -> None:
    resolver = FakeResolver({"img.example": [PUBLIC]})
    transport = FakeTransport(
        lambda request: httpx2.Response(200, headers={"Content-Type": "image/png"}, content=HTML)
    )
    message = await refused(
        "https://img.example/cat.png", resolver=resolver, transport_factory=transport
    )
    assert message == (
        "Refused the response from img.example: it is not a JPEG, PNG, GIF, WebP or AVIF image "
        "(judged by its first bytes)."
    )


async def test_non_image_stops_reading_after_its_first_bytes() -> None:
    body = Body([HTML] + [bytes(1024 * 1024)] * 100)
    resolver = FakeResolver({"img.example": [PUBLIC]})
    transport = FakeTransport(lambda request: httpx2.Response(200, stream=body))
    await refused("https://img.example/cat.png", resolver=resolver, transport_factory=transport)
    assert body.sent == 1


async def test_error_status_refused_without_echoing_the_body() -> None:
    resolver = FakeResolver({"img.example": [PUBLIC]})
    transport = FakeTransport(lambda request: httpx2.Response(404, content=HTML))
    message = await refused(
        "https://img.example/cat.png", resolver=resolver, transport_factory=transport
    )
    assert message == "img.example answered HTTP 404; check the URL."


async def test_compressed_body_refused() -> None:
    resolver = FakeResolver({"img.example": [PUBLIC]})
    transport = FakeTransport(
        lambda request: httpx2.Response(
            200, headers={"Content-Encoding": "gzip"}, stream=Body([PNG])
        )
    )
    message = await refused(
        "https://img.example/cat.png", resolver=resolver, transport_factory=transport
    )
    assert message == (
        "Refused the response from img.example: it came compressed, though none was asked for."
    )


@pytest.mark.parametrize(
    ("head", "mime_type"),
    [
        (b"\xff\xd8\xff\xe0\x00\x10JFIF\x00", "image/jpeg"),
        (b"\x89PNG\r\n\x1a\n", "image/png"),
        (b"GIF87a", "image/gif"),
        (b"GIF89a", "image/gif"),
        (b"RIFF\x24\x00\x00\x00WEBPVP8 ", "image/webp"),
        (b"\x00\x00\x00\x1cftypavif\x00\x00\x00\x00", "image/avif"),
        (b"\x00\x00\x00\x20ftypavis\x00\x00\x00\x00", "image/avif"),
        (b"\x00\x00\x00\x1cftypmif1\x00\x00\x00\x00", None),  # HEIF, even if AVIF-compatible
        (b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00", None),
        (b"RIFF\x24\x00\x00\x00WAVEfmt ", None),
        (b"%PDF-1.7\n", None),
        (b"<svg xmlns='http://www.w3.org/2000/svg'/>", None),
        (b"BM", None),
        (b"", None),
    ],
)
async def test_image_types_by_magic_bytes(head: bytes, mime_type: str | None) -> None:
    resolver = FakeResolver({"img.example": [PUBLIC]})
    transport = FakeTransport(
        lambda request: httpx2.Response(
            200, headers={"Content-Type": "image/png"}, stream=Body([head, bytes(64)])
        )
    )
    if mime_type is None:
        await refused("https://img.example/x", resolver=resolver, transport_factory=transport)
    else:
        fetched = await fetch_image(
            "https://img.example/x", resolver=resolver, transport_factory=transport
        )
        assert fetched.mime_type == mime_type


async def test_short_image_judged_at_the_end() -> None:
    resolver = FakeResolver({"img.example": [PUBLIC]})
    transport = FakeTransport(
        lambda request: httpx2.Response(200, stream=Body([b"\xff\xd8", b"\xff\xd9"]))
    )
    fetched = await fetch_image(
        "https://img.example/x.jpg", resolver=resolver, transport_factory=transport
    )
    assert fetched == FetchedFile(b"\xff\xd8\xff\xd9", "image/jpeg", "x.jpg")


@pytest.mark.parametrize("body", [b"", b"GIF8", b"\xff\xd8", b"<p>hi</p>"])
async def test_short_non_image_refused(body: bytes) -> None:
    resolver = FakeResolver({"img.example": [PUBLIC]})
    transport = FakeTransport(lambda request: httpx2.Response(200, stream=Body([body])))
    message = await refused(
        "https://img.example/x.gif", resolver=resolver, transport_factory=transport
    )
    assert "it is not a JPEG, PNG, GIF, WebP or AVIF image" in message


@pytest.mark.parametrize(
    ("path", "filename"),
    [
        ("/pics/cat.png", "cat.png"),
        ("/pics/CAT.PNG", "CAT.PNG"),
        ("/", "image.png"),
        ("", "image.png"),
        ("/pics/", "image.png"),
        ("/pics/.png", "image.png"),
        ("/download.php", "download.png"),
        ("/photo", "photo.png"),
        ("/photo.jpg", "photo.png"),
        ("/my%20cat.png", "my cat.png"),
        ("/a%2Fb%5Cc.png", "bc.png"),
        ("/%0d%0aevil.png", "evil.png"),
        ("/" + "x" * 300 + ".png", "x" * 100 + ".png"),
    ],
)
async def test_filename(path: str, filename: str) -> None:
    resolver = FakeResolver({"img.example": [PUBLIC]})
    fetched = await fetch_image(
        f"https://img.example{path}", resolver=resolver, transport_factory=FakeTransport(png)
    )
    assert fetched.filename == filename


async def test_jpeg_filename_keeps_jpeg_and_adds_jpg() -> None:
    resolver = FakeResolver({"img.example": [PUBLIC]})

    def jpeg(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, stream=Body([b"\xff\xd8\xff\xe0" + bytes(20)]))

    for path, filename in [("/a.jpeg", "a.jpeg"), ("/a.JPG", "a.JPG"), ("/a", "a.jpg")]:
        fetched = await fetch_image(
            f"https://img.example{path}", resolver=resolver, transport_factory=FakeTransport(jpeg)
        )
        assert fetched.filename == filename


async def test_filename_from_the_final_url() -> None:
    resolver = FakeResolver({"short.example": [PUBLIC], "cdn.example": [PUBLIC_2]})

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.headers["Host"] == "short.example":
            return redirect("https://cdn.example/files/cat.png")
        return png(request)

    fetched = await fetch_image(
        "https://short.example/x7", resolver=resolver, transport_factory=FakeTransport(handler)
    )
    assert fetched.filename == "cat.png"


# -- time, TLS and transport errors -----------------------------------------------------


async def test_whole_fetch_bounded_by_timeout() -> None:
    class Slow(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            await asyncio.sleep(10)
            raise AssertionError("not reached")

    resolver = FakeResolver({"img.example": [PUBLIC]})
    message = await refused(
        "https://img.example/cat.png", timeout_s=0.05, resolver=resolver, transport_factory=Slow
    )
    assert message == "Fetching the image took longer than 0.05 seconds."


async def test_transport_timeout() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("timed out")

    resolver = FakeResolver({"img.example": [PUBLIC]})
    message = await refused(
        "https://img.example/cat.png", resolver=resolver, transport_factory=FakeTransport(handler)
    )
    assert message == "img.example did not answer in time."


async def test_timeout_reaches_the_transport() -> None:
    resolver = FakeResolver({"img.example": [PUBLIC]})
    transport = FakeTransport(png)
    await fetch_image(
        "https://img.example/cat.png", timeout_s=7, resolver=resolver, transport_factory=transport
    )
    timeouts = transport.requests[0].extensions["timeout"]
    assert set(timeouts) == {"connect", "read", "write", "pool"}
    assert all(6.5 < value <= 7 for value in timeouts.values())  # what is left of 7 s


def test_bad_limits() -> None:
    with pytest.raises(ValueError, match="max_bytes"):
        asyncio.run(fetch_image("https://img.example/", max_bytes=0))
    with pytest.raises(ValueError, match="timeout_s"):
        asyncio.run(fetch_image("https://img.example/", timeout_s=0))


# -- transports -------------------------------------------------------------------------


async def test_every_request_gets_a_new_transport_closed_after_it() -> None:
    resolver = FakeResolver({"img.example": [PUBLIC], "cdn.example": [PUBLIC_2]})

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.headers["Host"] == "img.example":
            return redirect("https://cdn.example/cat.png")
        return png(request)

    transport = FakeTransport(handler)
    await fetch_image("https://img.example/x", resolver=resolver, transport_factory=transport)
    assert len(transport.requests) == 2
    assert transport.opened == transport.closed == 2


async def test_transport_closed_when_the_request_fails() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("Connection refused")

    transport = FakeTransport(handler)
    resolver = FakeResolver({"img.example": [PUBLIC]})
    await refused("https://img.example/x", resolver=resolver, transport_factory=transport)
    assert transport.opened == transport.closed == 1


async def test_default_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    transport = FakeTransport(png)

    def http_transport(*args: Any, **kwargs: Any) -> FakeTransport:
        made.append((args, kwargs))
        return transport()

    monkeypatch.setattr(httpx2, "AsyncHTTPTransport", http_transport)
    resolver = FakeResolver({"img.example": [PUBLIC]})
    fetched = await fetch_image("https://img.example/cat.png", resolver=resolver)
    assert fetched.content == PNG
    assert made == [((), {})]  # verify=True, and SSL_CERT_FILE and SSL_CERT_DIR honoured
    assert transport.closed == 1


# -- the setting and the tool error -----------------------------------------------------


def _settings(**values: Any) -> Settings:
    base: dict[str, Any] = {"url": "https://docs.example.com", "token_id": "i", "token_secret": "s"}
    return Settings(**base, **values, _env_file=None)


def test_url_fetch_on_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BOOKSTACK_MCP_URL_FETCH", raising=False)
    settings = _settings()
    assert settings.url_fetch is True
    require_url_fetch(settings)


def test_url_fetch_turned_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_URL_FETCH", "false")
    settings = _settings()
    assert settings.url_fetch is False
    with pytest.raises(FetchError, match=r"turned off .*BOOKSTACK_MCP_URL_FETCH"):
        require_url_fetch(settings)


def test_fetch_error_reaches_the_model() -> None:
    error = to_tool_error(FetchError("Refused the URL: it has no host."))
    assert error is not None
    assert str(error) == "Refused the URL: it has no host."
