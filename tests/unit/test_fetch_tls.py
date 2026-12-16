"""fetch_image's TLS checks against a local HTTPS server, through httpx2's real transport.

The connection goes to the checked address while the server name (SNI) and the certificate
check go by the host name in the URL. The CA and the server certificate, for `img.example`,
are made for each test run and live only in tmp_path.
"""

from __future__ import annotations

import asyncio
import datetime
import ssl
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import httpx2
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from bookstack_mcp.fetch import guarded
from bookstack_mcp.fetch.guarded import FetchedFile, FetchError, fetch_image

PUBLIC = "93.184.215.14"
PUBLIC_V6 = "2606:4700:4700::1111"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(24)


@dataclass
class Server:
    port: int
    client_context: ssl.SSLContext
    """Trusts the test CA only."""
    server_names: list[str | None] = field(default_factory=list)
    """The server name each TLS client sent."""
    hosts: list[str] = field(default_factory=list)
    """The Host header of each request."""
    redirect: str | None = None
    """Where the first request is redirected to, if anywhere."""


def _usage(*, ca: bool) -> x509.KeyUsage:
    return x509.KeyUsage(
        digital_signature=True,
        content_commitment=False,
        key_encipherment=False,
        data_encipherment=False,
        key_agreement=False,
        key_cert_sign=ca,
        crl_sign=ca,
        encipher_only=False,
        decipher_only=False,
    )


def _certificates(directory: Path) -> tuple[bytes, Path, Path]:
    """A CA, and a certificate for `img.example` signed by it: the CA as PEM, and the paths of
    the server certificate and key."""
    now = datetime.datetime.now(datetime.UTC)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "bookstack-mcp fetch test CA")])
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(_usage(ca=True), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), False)
        .sign(ca_key, hashes.SHA256())
    )
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "img.example")]))
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("img.example")]), False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(_usage(ca=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), False
        )
        .sign(ca_key, hashes.SHA256())
    )
    cert_file = directory / "server.pem"
    key_file = directory / "server-key.pem"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return ca.public_bytes(serialization.Encoding.PEM), cert_file, key_file


@pytest.fixture
async def server(tmp_path: Path) -> AsyncIterator[Server]:
    ca_pem, cert_file, key_file = _certificates(tmp_path)
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(cert_file, key_file)
    seen = Server(0, ssl.create_default_context(cadata=ca_pem.decode()))

    def server_name(_: ssl.SSLObject, name: str | None, __: ssl.SSLContext) -> None:
        seen.server_names.append(name)

    context.sni_callback = server_name  # type: ignore[assignment]

    writers: list[asyncio.StreamWriter] = []

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writers.append(writer)
        while True:  # keep the connection open, so a reused one would serve the next request
            try:
                head = await reader.readuntil(b"\r\n\r\n")
            except (asyncio.IncompleteReadError, ConnectionError, ssl.SSLError):
                break  # the client closed the connection or refused the certificate
            for line in head.decode("latin-1").split("\r\n")[1:]:
                name, _, value = line.partition(":")
                if name.lower() == "host":
                    seen.hosts.append(value.strip())
            if seen.redirect is not None and len(seen.hosts) == 1:
                writer.write(
                    f"HTTP/1.1 302 Found\r\nLocation: {seen.redirect}\r\n"
                    "Content-Length: 0\r\n\r\n".encode()
                )
            else:
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\n"
                    + f"Content-Length: {len(PNG)}\r\n\r\n".encode()
                    + PNG
                )
            await writer.drain()
        writer.close()

    listener = await asyncio.start_server(answer, "127.0.0.1", 0, ssl=context)
    seen.port = listener.sockets[0].getsockname()[1]
    async with listener:
        try:
            yield seen
        finally:  # a connection left open would hold up the server's closing
            for writer in writers:
                writer.close()


class ToLoopback(httpx2.AsyncBaseTransport):
    """httpx2's transport, with each request sent to the test server on 127.0.0.1 in place of
    the checked public address in its URL, its Host header and server name extension
    unchanged. Each one is new, as `transport_factory` makes them."""

    def __init__(self, server: Server, addresses: list[str]) -> None:
        self.inner = httpx2.AsyncHTTPTransport(verify=server.client_context)
        self.port = server.port
        self.addresses = addresses

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.addresses.append(request.url.host)
        request.url = request.url.copy_with(host="127.0.0.1", port=self.port)
        return await self.inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self.inner.aclose()


async def public(host: str, port: int) -> Sequence[str]:
    return [PUBLIC]


async def test_tls_checked_for_the_host_name(server: Server) -> None:
    addresses: list[str] = []
    fetched = await fetch_image(
        "https://img.example/cat.png",
        resolver=public,
        transport_factory=lambda: ToLoopback(server, addresses),
    )
    assert fetched == FetchedFile(PNG, "image/png", "cat.png")
    assert addresses == [PUBLIC]
    assert server.server_names == ["img.example"]
    assert server.hosts == ["img.example"]


async def test_certificate_for_another_name_refused(server: Server) -> None:
    with pytest.raises(FetchError) as info:
        await fetch_image(
            "https://other.example/cat.png",
            resolver=public,
            transport_factory=lambda: ToLoopback(server, []),
        )
    assert str(info.value) == "The TLS certificate of other.example could not be verified."
    assert server.server_names == ["other.example"]
    assert server.hosts == []


async def test_redirect_to_another_name_on_the_same_address_checks_its_certificate(
    server: Server,
) -> None:
    server.redirect = "https://other.example/cat.png"
    with pytest.raises(FetchError) as info:
        await fetch_image(
            "https://img.example/cat.png",
            resolver=public,
            transport_factory=lambda: ToLoopback(server, []),
        )
    assert str(info.value) == "The TLS certificate of other.example could not be verified."
    assert server.server_names == ["img.example", "other.example"]
    assert server.hosts == ["img.example"]


class KeptOpen(ToLoopback):
    """A transport whose `aclose` leaves its connections open, as a careless factory's might."""

    async def aclose(self) -> None:
        pass


async def test_no_connection_reused_even_from_a_transport_left_open(server: Server) -> None:
    shared = KeptOpen(server, [])  # handed out for every request, and never closed
    try:
        fetched = await fetch_image(
            "https://img.example/a.png", resolver=public, transport_factory=lambda: shared
        )
        assert fetched.filename == "a.png"
        with pytest.raises(FetchError) as info:
            await fetch_image(
                "https://other.example/b.png", resolver=public, transport_factory=lambda: shared
            )
    finally:
        await shared.inner.aclose()
    assert str(info.value) == "The TLS certificate of other.example could not be verified."
    assert server.server_names == ["img.example", "other.example"]
    assert server.hosts == ["img.example"]


async def test_stalled_tls_handshake_gives_way_within_the_connect_cap(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    # httpx2 bounds the TLS handshake by the connect timeout, as it does the TCP connect, so
    # each gets half the cap: an address that takes the connection but never answers the
    # handshake gives way to the next one within the cap, not twice it.
    monkeypatch.setattr(guarded, "CONNECT_TRY_S", 1.0)
    loop = asyncio.get_running_loop()
    stalled: list[asyncio.StreamWriter] = []
    tries: list[tuple[str, float]] = []

    async def stall(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        stalled.append(writer)
        await reader.read()  # never answers; returns when the client gives up

    class Routed(httpx2.AsyncBaseTransport):
        """The IPv6 address to the silent server, the other to the test server."""

        def __init__(self) -> None:
            self.inner = httpx2.AsyncHTTPTransport(verify=server.client_context)

        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            tries.append((request.url.host, loop.time()))
            port = silent_port if request.url.host == PUBLIC_V6 else server.port
            request.url = request.url.copy_with(host="127.0.0.1", port=port)
            return await self.inner.handle_async_request(request)

        async def aclose(self) -> None:
            await self.inner.aclose()

    async def both(host: str, port: int) -> Sequence[str]:
        return [PUBLIC_V6, PUBLIC]

    silent = await asyncio.start_server(stall, "127.0.0.1", 0)
    silent_port = silent.sockets[0].getsockname()[1]
    async with silent:
        try:
            fetched = await fetch_image(
                "https://img.example/cat.png", resolver=both, transport_factory=Routed
            )
        finally:
            for writer in stalled:
                writer.close()
    assert fetched.content == PNG
    assert [host for host, _ in tries] == [PUBLIC_V6, PUBLIC]
    assert tries[1][1] - tries[0][1] < 0.8  # 0.5 s for the handshake; 1 s before the halving
