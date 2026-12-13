"""TLS verification of BookStackClient against a local HTTPS server signed by a test CA.

The CA and the server certificate are made for each test run and live only in tmp_path.
"""

from __future__ import annotations

import asyncio
import datetime
import ipaddress
import json
import shutil
import ssl
import subprocess
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from bookstack_mcp.__main__ import make_client
from bookstack_mcp.client import BookStackClient, BookStackUnavailable, RetryPolicy
from bookstack_mcp.config import Settings

SYSTEM = {
    "version": "v26.09.2",
    "instance_id": "abc",
    "app_name": "BookStack",
    "app_logo": None,
    "base_url": "https://127.0.0.1",
}


@dataclass(frozen=True)
class TlsServer:
    url: str
    ca_file: Path
    """The test CA as a PEM file."""
    ca_dir: Path
    """A directory holding the test CA under its subject hash, as `openssl rehash` names it."""


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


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


def _certificates(directory: Path) -> tuple[Path, Path, Path]:
    """Write a CA, and a server certificate for 127.0.0.1 signed by it. Returns the paths of
    the CA certificate, the server certificate and the server key."""
    now = datetime.datetime.now(datetime.UTC)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = _name("bookstack-mcp test CA")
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
        .subject_name(_name("127.0.0.1"))
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(_usage(ca=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), False
        )
        .sign(ca_key, hashes.SHA256())
    )
    ca_file = directory / "ca.pem"
    cert_file = directory / "server.pem"
    key_file = directory / "server-key.pem"
    ca_file.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return ca_file, cert_file, key_file


def _hashed_dir(ca_file: Path, directory: Path) -> Path:
    """A CA directory as OpenSSL's capath expects: the certificate named `<subject hash>.0`."""
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("the openssl command is needed to name the CA by its subject hash")
    subject_hash = subprocess.run(  # noqa: S603 - fixed argument list, no shell
        [openssl, "x509", "-subject_hash", "-noout", "-in", str(ca_file)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    directory.mkdir()
    shutil.copy(ca_file, directory / f"{subject_hash}.0")
    return directory


async def _answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        await reader.readuntil(b"\r\n\r\n")
    except (asyncio.IncompleteReadError, ConnectionError, ssl.SSLError):
        writer.close()  # the client refused the certificate
        return
    body = json.dumps(SYSTEM).encode()
    writer.write(
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
        + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
        + body
    )
    await writer.drain()
    writer.close()


@pytest.fixture
async def tls_server(tmp_path: Path) -> AsyncIterator[TlsServer]:
    ca_file, cert_file, key_file = _certificates(tmp_path)
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(cert_file, key_file)
    server = await asyncio.start_server(_answer, "127.0.0.1", 0, ssl=context)
    port = server.sockets[0].getsockname()[1]
    async with server:
        yield TlsServer(
            url=f"https://127.0.0.1:{port}",
            ca_file=ca_file,
            ca_dir=_hashed_dir(ca_file, tmp_path / "ca-dir"),
        )


def _settings(server: TlsServer, ca_bundle: Path) -> Settings:
    values: dict[str, Any] = {
        "url": server.url,
        "token_id": "id",
        "token_secret": "secret",
        "ca_bundle": ca_bundle,
    }
    return Settings(**values, _env_file=None)


async def test_ca_bundle_file_is_trusted(tls_server: TlsServer) -> None:
    async with make_client(_settings(tls_server, tls_server.ca_file)) as client:
        assert (await client.system()).version == "v26.09.2"


async def test_ca_bundle_directory_is_trusted(tls_server: TlsServer) -> None:
    async with make_client(_settings(tls_server, tls_server.ca_dir)) as client:
        assert (await client.system()).version == "v26.09.2"


async def test_ca_directory_without_the_ca_is_refused(
    tls_server: TlsServer, tmp_path: Path
) -> None:
    empty = tmp_path / "empty-ca-dir"
    empty.mkdir()
    async with BookStackClient(
        tls_server.url, "id", "secret", verify=empty, retry=RetryPolicy(max_attempts=1)
    ) as client:
        with pytest.raises(BookStackUnavailable):
            await client.system()
