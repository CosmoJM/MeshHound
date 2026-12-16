"""Small local servers for tests: an HTTP service to monitor and an Apprise json:// receiver."""

import asyncio
import json


class HttpStub:
    """A tiny HTTP/1.1 server: GET answers with `status`; POST bodies are recorded and answered with
    `post_status` (the Apprise json:// capture)."""

    def __init__(self):
        self.status = 200
        self.status_for = None  # optional path -> status
        self.post_status = 200
        self.posts: list[dict] = []
        self.port = 0
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        self._server.close()
        await self._server.wait_closed()

    async def _handle(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            request = await r.readline()
            if not request.strip():
                return  # a bare TCP connect, as a TCP monitor makes
            headers = {}
            while (line := await r.readline()) not in (b"\r\n", b""):
                k, _, v = line.decode("latin-1").partition(":")
                headers[k.strip().lower()] = v.strip()
            body = await r.readexactly(int(headers.get("content-length") or 0))
            if request.startswith(b"POST"):
                self.posts.append(json.loads(body))
                status = self.post_status
            else:
                path = request.split()[1].decode()
                status = self.status_for(path) if self.status_for else self.status
            w.write(f"HTTP/1.1 {status} X\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok".encode())
            await w.drain()
        finally:
            w.close()
