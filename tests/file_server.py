"""A local file server on 127.0.0.1 (port 0) for the download tests (V2 F1, F2, F4): files served whole or by range,
with validators, digests, a speed cap, and the ways hosts misbehave. Each file is one `Served` entry; a test adds
the files it needs (`FileServer.add`) and reads what was asked (`requests`)."""

from __future__ import annotations

import http.server
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Callable


@dataclass
class Served:
    body: bytes | Callable[[], bytes]
    content_type: str = "application/octet-stream"
    etag: str | Callable[[], str] | None = '"v1"'
    ranges: str = "yes"                   # yes | ignore (200 whole) | wrong (a wrong Content-Range) | short-total
    status: int = 200                     # another status (403, 404) for every request
    bytes_per_second: float | None = None  # a speed cap
    headers: dict = field(default_factory=dict)
    total: int | None = None              # ranges=short-total: the length the host claims first (and then serves)
    no_more: bool = False                 # 416 for a range at or past `total`


class FileServer:
    def __init__(self) -> None:
        self.files: dict[str, Served] = {}
        self.requests: list[dict] = []
        self.lock = threading.Lock()
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):  # noqa: D401 - quiet
                pass

            def handle(self):
                try:
                    super().handle()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass                        # a kept-alive connection the client closed

            def do_GET(self):  # noqa: N802
                try:
                    server.handle(self)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass                        # the client closed a body it did not want (a probe, a cut)

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def add(self, path: str, served: Served) -> str:
        self.files[path] = served
        return self.url + path

    def asked(self, path: str) -> list[dict]:
        with self.lock:
            return [r for r in self.requests if r["path"] == path]

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    # -- serving
    def handle(self, h: http.server.BaseHTTPRequestHandler) -> None:
        path = h.path.split("?")[0]
        rng = h.headers.get("Range")
        with self.lock:
            self.requests.append({"path": path, "range": rng})
        f = self.files.get(path)
        if f is None:
            return self.send(h, 404, b"not found", {"Content-Type": "text/plain"})
        body = f.body() if callable(f.body) else f.body
        etag = f.etag() if callable(f.etag) else f.etag
        heads = {"Content-Type": f.content_type, **({"ETag": etag} if etag else {}), **f.headers}
        if f.status != 200:
            return self.send(h, f.status, b"<html><body>no</body></html>", {"Content-Type": "text/html"})
        m = re.fullmatch(r"bytes=(\d+)-(\d*)", rng or "")
        if not m or f.ranges == "ignore":
            return self.send(h, 200, body, heads, f.bytes_per_second)
        start = int(m.group(1))
        size = len(body) if f.total is None else f.total
        if f.ranges == "short-total" and start >= (f.total or 0):
            size = len(body)                  # asked past the short length: the rest exists after all
        if start >= size or (f.no_more and start >= len(body)):
            return self.send(h, 416, b"", {"Content-Range": f"bytes */{size}"})
        end = min(int(m.group(2)) if m.group(2) else size - 1, size - 1)
        if f.ranges == "wrong":
            start, end = start + 1, end      # one byte off
        heads["Content-Range"] = f"bytes {start}-{end}/{size}"
        self.send(h, 206, body[start:end + 1], heads, f.bytes_per_second)

    def send(self, h, status: int, data: bytes, heads: dict, rate: float | None = None) -> None:
        try:
            h.send_response(status)
            for k, v in heads.items():
                h.send_header(k, v)
            h.send_header("Content-Length", str(len(data)))
            h.end_headers()
            step = 256 * 1024
            for i in range(0, len(data), step):
                h.wfile.write(data[i:i + step])
                if rate:
                    time.sleep(step / rate)
        except (BrokenPipeError, ConnectionResetError):
            pass
