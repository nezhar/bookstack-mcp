"""Forward loopback ports inside a VibePod agent container to the local MCP stack.

Run inside the agent container (deploy/local/vibepod-forward-hook.sh starts it at Claude
Code session start), so `bookstack-mcp.localhost:8000`, the server's public URL, reaches it
also in a client that takes names under `.localhost` for loopback. It listens on 127.0.0.1 only
and never reads or logs what passes through.

Usage: python vibepod_forward.py LISTEN_PORT=HOST:PORT [...]
"""

import asyncio
import logging
import sys
from collections.abc import Awaitable, Callable

log = logging.getLogger("vibepod-forward")


def parse_route(spec: str) -> tuple[int, str, int]:
    """`8000=bookstack-mcp:8000` as (8000, "bookstack-mcp", 8000)."""
    listen, sep, target = spec.partition("=")
    host, colon, port = target.rpartition(":")
    if not sep or not colon or not host:
        raise ValueError(f"route must be LISTEN_PORT=HOST:PORT, not {spec!r}")
    listen_port, target_port = int(listen), int(port)
    for value in (listen_port, target_port):
        if not 0 < value < 65536:
            raise ValueError(f"port out of range in {spec!r}")
    return listen_port, host, target_port


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
    except (ConnectionError, OSError):
        writer.close()


Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


def _handler(host: str, port: int) -> Handler:
    async def handle(client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter) -> None:
        try:
            upstream_r, upstream_w = await asyncio.open_connection(host, port)
        except OSError as exc:
            log.warning("cannot reach %s:%d: %s", host, port, exc.strerror or type(exc).__name__)
            client_w.close()
            return
        try:
            await asyncio.gather(_pipe(client_r, upstream_w), _pipe(upstream_r, client_w))
        finally:
            for writer in (client_w, upstream_w):
                writer.close()

    return handle


async def serve(
    routes: list[tuple[int, str, int]], bind: str = "127.0.0.1"
) -> list[asyncio.Server]:
    """Start one listener per route and return them, already serving."""
    servers = []
    for listen_port, host, port in routes:
        servers.append(await asyncio.start_server(_handler(host, port), bind, listen_port))
        log.info("forwarding %s:%d to %s:%d", bind, listen_port, host, port)
    return servers


async def _main(specs: list[str]) -> None:
    servers = await serve([parse_route(spec) for spec in specs])
    await asyncio.gather(*(server.serve_forever() for server in servers))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(message)s")
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    asyncio.run(_main(sys.argv[1:]))
