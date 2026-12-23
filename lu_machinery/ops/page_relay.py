"""Stdlib-only byte relay on both sides of the page-check browser's network boundary (#3154).

Each route is ``LISTEN=CONNECT``. An end is ``tcp:HOST:PORT``, ``unix:PATH``, or ``fd:N`` for a listening
Unix socket the parent already bound. A listening HOST may name several addresses, with commas; one whose
address family this network does not have is left out. The relay prints one JSON list with each route's TCP port (null for the
others) once it listens, and ends when its stdin closes, so it never outlives the process that started it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import sys


async def _listen(end: str, handler) -> asyncio.Server:
    kind, _, value = end.partition(":")
    if kind == "fd":
        return await asyncio.start_unix_server(handler, sock=socket.socket(fileno=int(value)))
    if kind == "unix":
        return await asyncio.start_unix_server(handler, value)
    host, _, port = value.rpartition(":")
    return await asyncio.start_server(handler, host.split(","), int(port))


async def _connect(end: str):
    kind, _, value = end.partition(":")
    if kind == "unix":
        return await asyncio.open_unix_connection(value)
    host, _, port = value.rpartition(":")
    return await asyncio.open_connection(host, int(port))


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    writer.write_eof()


def _handler(connect: str):
    async def relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writers = [writer]
        try:
            with contextlib.suppress(OSError):
                far_reader, far_writer = await _connect(connect)
                writers.append(far_writer)
                # A reset on either side ends the gather, so the other side is closed too instead of waiting.
                await asyncio.gather(_pump(reader, far_writer), _pump(far_reader, writer))
        finally:
            for stream in writers:
                stream.close()

    return relay


async def _run(routes: list[str]) -> None:
    servers = []
    for route in routes:
        listen, _, connect = route.partition("=")
        servers.append((listen, await _listen(listen, _handler(connect))))
    print(json.dumps([server.sockets[0].getsockname()[1] if listen.startswith("tcp:") else None
                      for listen, server in servers]), flush=True)
    await asyncio.to_thread(sys.stdin.buffer.read)


if __name__ == "__main__":
    asyncio.run(_run(sys.argv[1:]))
