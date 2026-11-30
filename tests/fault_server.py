"""Raw-socket HTTP/1.1 server that misbehaves on purpose, selected by path."""
from __future__ import annotations

import socket
import threading
import time


def _read_request(conn: socket.socket) -> tuple[str, bytes] | None:
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv(65536)
        if not chunk:
            return None
        buf += chunk
    head, _, rest = buf.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    path = lines[0].split(" ")[1]
    length = 0
    for line in lines[1:]:
        k, _, v = line.partition(":")
        if k.strip().lower() == "content-length":
            length = int(v.strip())
    while len(rest) < length:
        chunk = conn.recv(65536)
        if not chunk:
            break
        rest += chunk
    return path, head


class FaultServer:
    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(128)
        self.port = self.sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.connections = 0
        self.requests: list[str] = []
        self._stop = False
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self) -> None:
        self._stop = True
        self.sock.close()

    def _accept(self) -> None:
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            while True:
                req = _read_request(conn)
                if req is None:
                    return
                path, _ = req
                self.requests.append(path)
                keep = self._respond(conn, path)
                if not keep:
                    return
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _respond(self, conn: socket.socket, path: str) -> bool:
        p = path.split("?")[0]
        if p == "/ok":
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            return True
        if p == "/truncated":          # promise 100 bytes, send 10, close
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n0123456789")
            return False
        if p == "/reset":              # RST before any response
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")
            return False
        if p == "/close-no-response":
            return False
        if p == "/garbage":
            conn.sendall(b"NOT HTTP AT ALL\r\n\r\n")
            return False
        if p == "/bad-chunked":
            conn.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\nZZ\r\n")
            return False
        if p == "/chunked-trailers":
            conn.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nTrailer: X-T\r\n\r\n"
                         b"5\r\nhello\r\n6\r\n world\r\n0\r\nX-T: done\r\n\r\n")
            return True
        if p == "/no-length-close":    # body delimited by connection close (HTTP/1.0 style)
            conn.sendall(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + b"z" * 5000)
            return False
        if p == "/close-after":        # respond with keep-alive, then close shortly after (stale pool conn)
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            time.sleep(0.02)
            return False
        if p == "/http10":
            conn.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: 2\r\n\r\nok")
            return False
        if p == "/100-continue-then-200":
            conn.sendall(b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            return True
        if p == "/huge-header":
            conn.sendall(b"HTTP/1.1 200 OK\r\nX-Big: " + b"a" * 200_000 + b"\r\nContent-Length: 0\r\n\r\n")
            return False
        if p == "/many-headers":
            hs = b"".join(b"X-%d: v\r\n" % i for i in range(500))
            conn.sendall(b"HTTP/1.1 200 OK\r\n" + hs + b"Content-Length: 0\r\n\r\n")
            return True
        if p == "/stall-body":         # headers, then nothing forever
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nab")
            time.sleep(30)
            return False
        if p == "/stall-big":          # large known length (deferred body path), then stall
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000000\r\n\r\n" + b"b" * 300_000)
            time.sleep(30)
            return False
        if p == "/truncated-big":      # large known length, connection closes halfway
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000000\r\n\r\n" + b"t" * 500_000)
            return False
        if p == "/stall-headers":
            time.sleep(30)
            return False
        if p == "/bad-gzip":
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\nContent-Length: 10\r\n\r\nnotgzip!!!")
            return True
        if p == "/status-999":
            conn.sendall(b"HTTP/1.1 999 Weird\r\nContent-Length: 0\r\n\r\n")
            return True
        conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
        return True
