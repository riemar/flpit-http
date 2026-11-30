"""
Copyright (c) .NET Foundation and Contributors.
Copyright (c) FlpIt
SPDX-License-Identifier: MIT

Ported to pytest/Python from the .NET Runtime System.Net.Http HttpProtocolTests.cs:
https://github.com/dotnet/runtime/blob/main/src/libraries/Common/tests/System/Net/Http/HttpProtocolTests.cs

Original source attribution: .NET Foundation / dotnet/runtime, MIT License.
This file is an independent Python port adapted to flpit-http's API and semantics.

Ported (HTTP/1.1 only; .NET test names and InlineData kept):
GetAsync_ExpectedStatusCodeAndReason_Success, GetAsync_StatusLineNotFollowRFC_SuccessOnCore,
GetAsync_InvalidStatusLine_ThrowsException, GetAsyncVersion11_BadResponseVersion_Throws,
GetAsync_ResponseVersion10or11_Success, GetAsync_ResponseHasNormalLineEndings_Success,
GetAsync_Chunked_VaryingSizeChunks_ReceivedCorrectly, CustomMethod_SentUppercasedIfKnown.
Not ported: HTTP/2 and HTTP/3, proxy, TLS and platform-handler tests (out of scope for this client).

Adaptations: HttpRequestException is flpit.http.HttpRequestError; a one-shot Python loopback
server writes the exact bytes from the .NET test in place of LoopbackServer.CreateClientAndServerAsync.
"""
from __future__ import annotations

import random
import socket
import threading

import pytest

from flpit.http import HttpClient, HttpRequestError as HttpRequestException


class Loopback:
    """Accept one connection, read the request head, write ``response`` (bytes or callable)."""

    def __init__(self, response):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}/"
        self.request_line = None
        self._response = response
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()

    def _run(self):
        conn, _ = self.sock.accept()
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += conn.recv(65536)
        self.request_line = buf.split(b"\r\n", 1)[0].decode("latin-1")
        r = self._response
        if callable(r):
            r(conn)
        else:
            conn.sendall(r)
        conn.close()
        self.sock.close()


def _get(response, method="GET"):
    lb = Loopback(response)
    r = HttpClient(timeout=5).send(method, lb.url)
    return r, r.content, lb


def _ok(status_line: str) -> bytes:
    return f"{status_line}\r\nConnection: close\r\nContent-Length: 0\r\n\r\n".encode("latin-1")


@pytest.mark.parametrize("status_line,code,reason", [
    ("HTTP/1.1 200 OK", 200, "OK"),
    ("HTTP/1.1 200 Sure why not?", 200, "Sure why not?"),
    ("HTTP/1.1 200 OK\x80", 200, "OK?"),
    ("HTTP/1.1 200 O K", 200, "O K"),
    ("HTTP/1.1 201 Created", 201, "Created"),
    ("HTTP/1.1 202 Accepted", 202, "Accepted"),
    ("HTTP/1.1 299 This is not a real status code", 299, "This is not a real status code"),
    ("HTTP/1.1 345 redirect to nowhere", 345, "redirect to nowhere"),
    ("HTTP/1.1 400 Bad Request", 400, "Bad Request"),
    ("HTTP/1.1 500 Internal Server Error", 500, "Internal Server Error"),
    ("HTTP/1.1 555 we just don't like you", 555, "we just don't like you"),
    ("HTTP/1.1 600 still valid", 600, "still valid"),
])
def test_GetAsync_ExpectedStatusCodeAndReason_Success(status_line, code, reason):
    r, _, _ = _get(_ok(status_line))
    assert r.status_code == code
    # .NET decodes reason bytes as ASCII and maps 0x80 to '?'; latin-1 decoding gives '\x80'.
    assert r.reason_phrase.replace("\x80", "?") == reason


@pytest.mark.parametrize("status_line,code,reason", [
    ("HTTP/1.1 200      ", 200, "     "),
    ("HTTP/1.1 200      Something", 200, "     Something"),
    ("HTTP/1.1 200", 200, ""),
    ("HTTP/1.1 200 O\tK", 200, "O\tK"),
    ("HTTP/1.1 200 O    \t\t  \t\t\t\t  \t K", 200, "O    \t\t  \t\t\t\t  \t K"),
])
def test_GetAsync_StatusLineNotFollowRFC_SuccessOnCore(status_line, code, reason):
    r, _, _ = _get(_ok(status_line))
    assert r.status_code == code
    assert r.reason_phrase == reason


@pytest.mark.parametrize("status_line", [
    "HTTP/1.1 2345", "HTTP/A.1 200 OK", "HTTP/X.Y.Z 200 OK", "HTTP/0.1 200 OK", "HTTP/3.5 200 OK",
    "HTTP/1.12 200 OK", "HTTP/12.1 200 OK", "HTTP/1.1 200 O\rK", "HTTP/1.A 200 OK", "HTTP/1.1 ",
    "HTTP/1.1 !11", "HTTP/1.1 a11", "HTTP/1.1 abc", "HTTP/1.1\t\t", "HTTP/1.1\t", "HTTP/1.1  ",
    "HTTP/1.1 200OK", "HTTP/1.1 20c", "HTTP/1.1 23", "HTTP/1.1 2bc", "HTTP 1.1 200 OK", "HTTP/1.1",
    "HTTP\\1.1 200 OK", "NOTHTTP/1.1 200 OK",
    # GetAsync_InvalidStatusLine_ThrowsExceptionOnSocketsHttpHandler
    "HTTP/1.1\t200 OK", "HTTP/1.1 200\tOK", "HTTP/1.1 200\t",
])
def test_GetAsync_InvalidStatusLine_ThrowsException(status_line):
    with pytest.raises(HttpRequestException):
        _get(_ok(status_line))


@pytest.mark.parametrize("major,minor", [(0, 0), (0, 1), (0, 9), (2, 0), (2, 1), (3, 0), (4, 2)])
def test_GetAsyncVersion11_BadResponseVersion_Throws(major, minor):
    with pytest.raises(HttpRequestException):
        _get(_ok(f"HTTP/{major}.{minor} 200 OK"))


@pytest.mark.parametrize("minor", [0, 1])
def test_GetAsync_ResponseVersion10or11_Success(minor):
    r, _, _ = _get(_ok(f"HTTP/1.{minor} 200 OK"))
    assert r.version == f"HTTP/1.{minor}"


@pytest.mark.parametrize("line_ending", ["\r\n", "\n"])
def test_GetAsync_ResponseHasNormalLineEndings_Success(line_ending):
    resp = "HTTP/1.1 200 OK\nConnection: close\nServer: TestServer\nContent-Length: 0\n\n".replace("\n", line_ending)
    r, _, _ = _get(resp.encode())
    assert r.status_code == 200 and r.reason_phrase == "OK"


@pytest.mark.parametrize("max_chunk", [1, 2, 10, 100, 1000])
@pytest.mark.parametrize("line_ending", ["\n", "\r\n"])
@pytest.mark.parametrize("copy_to", [False, True])
def test_GetAsync_Chunked_VaryingSizeChunks_ReceivedCorrectly(max_chunk, line_ending, copy_to):
    rnd = random.Random(42)
    expected = rnd.randbytes(100_000)

    def write(conn):
        out = [f"HTTP/1.1 200 OK{line_ending}Transfer-Encoding: chunked{line_ending}{line_ending}".encode()]
        sent = 0
        while sent < len(expected):
            n = rnd.randint(1, min(len(expected) - sent, max_chunk))
            out += [f"{n:X}{line_ending}".encode(), expected[sent:sent + n], line_ending.encode()]
            sent += n
        out.append(f"0{line_ending}{line_ending}".encode())
        conn.sendall(b"".join(out))

    lb = Loopback(write)
    with HttpClient(timeout=10).get(lb.url, stream=True) as r:
        data = b"".join(r.iter_bytes(4096))
    assert data == expected


@pytest.mark.parametrize("specified,expected", [
    ("get", "GET"), ("head", "HEAD"), ("post", "POST"), ("put", "PUT"), ("delete", "DELETE"),
    ("options", "OPTIONS"), ("trace", "TRACE"), ("patch", "PATCH"), ("other", "other"), ("SometHING", "SometHING"),
])
def test_CustomMethod_SentUppercasedIfKnown(specified, expected):
    _, _, lb = _get(_ok("HTTP/1.1 200 OK"), method=specified)
    assert lb.request_line.split(" ")[0] == expected
