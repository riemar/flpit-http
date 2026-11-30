from __future__ import annotations

import json as _json
import threading
from collections.abc import Iterable, Iterator, Mapping
from typing import Any
from urllib.parse import urlencode, urljoin

from flpit.task import CancellationToken, OperationCanceledError, Task, TaskCompletionSource

from . import _native as N
from ._errors import HttpRequestError, HttpStatusError, HttpTimeoutError, InvalidHeaderError

class Headers:
    """Ordered, case-insensitive multi-value headers. ``h[name] = v`` replaces, ``add`` appends."""

    __slots__ = ("_items",)

    def __init__(self, items: Any = None) -> None:
        self._items: list[tuple[str, str]] = []
        if items is not None:
            self.extend(items)

    def extend(self, items: Any) -> None:
        pairs = items.items() if isinstance(items, (Mapping, Headers)) else items
        for k, v in pairs:
            self.add(k, v)

    def add(self, name: str, value: str) -> None:
        self._items.append((str(name), str(value)))

    def __setitem__(self, name: str, value: str) -> None:
        self.remove(name)
        self.add(name, value)

    def remove(self, name: str) -> None:
        n = name.lower()
        self._items = [p for p in self._items if p[0].lower() != n]

    __delitem__ = remove

    def get(self, name: str, default: str | None = None) -> str | None:
        values = self.get_all(name)
        return ", ".join(values) if values else default

    def __getitem__(self, name: str) -> str:
        value = self.get(name)
        if value is None:
            raise KeyError(name)
        return value

    def get_all(self, name: str) -> list[str]:
        n = name.lower()
        return [v for k, v in self._items if k.lower() == n]

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and bool(self.get_all(name))

    def items(self) -> list[tuple[str, str]]:
        return list(self._items)

    def clear(self) -> None:
        self._items.clear()

    def copy(self) -> Headers:
        return Headers(self._items)

    def __iter__(self) -> Iterator[str]:
        seen: set[str] = set()
        for k, _ in self._items:
            if k.lower() not in seen:
                seen.add(k.lower())
                yield k

    def __len__(self) -> int:
        return len(self._items)

    def __repr__(self) -> str:
        return f"Headers({self._items!r})"


class _TokenLink:
    """A flpit CancellationToken linked to a native CancellationTokenSource.

    The token's callback can run on another thread at the moment the request finishes and the
    link is closed; the lock makes "cancel" and "free" mutually exclusive, so the native handle
    is never used after it was freed.
    """

    __slots__ = ("cts", "reg", "_lock", "_lib")

    def __init__(self, token: CancellationToken | None) -> None:
        self.cts = None
        self.reg = None
        self._lock = threading.Lock()
        if token is not None and token.can_be_cancelled:
            self._lib = N.lib()
            self.cts = self._lib.fh_cts_new()
            self.reg = token.register(self._cancel)

    def _cancel(self) -> None:
        with self._lock:
            if self.cts is not None:
                self._lib.fh_cts_cancel(self.cts)

    def close(self) -> None:
        reg, self.reg = self.reg, None
        if reg is not None:
            reg.dispose()
        with self._lock:
            cts, self.cts = self.cts, None
        if cts is not None:
            self._lib.fh_free(cts)


def _raise_for(raw: N.RawResponse, token: CancellationToken | None) -> None:
    if raw.error_kind == N.ERR_CANCELED:
        raise OperationCanceledError(token=token)
    if raw.error_kind == N.ERR_TIMEOUT:
        raise HttpTimeoutError(raw.error)
    if raw.error_kind == N.ERR_FORMAT:
        raise InvalidHeaderError(raw.error)
    raise HttpRequestError(raw.error)


def _check_body_read(result: int, expected: int, token: CancellationToken | None) -> None:
    if result == expected:
        return
    if result == N.READ_INTO_CANCELED:
        raise OperationCanceledError(token=token)
    if result == N.READ_INTO_TIMEOUT:
        raise HttpTimeoutError("HttpClient.timeout elapsed while reading the response body")
    raise HttpRequestError("the response ended before its Content-Length, or the connection failed")


class HttpResponse:
    """A response. Buffered by default; with ``stream=True`` read the body with ``read()`` /
    ``iter_bytes()`` and close it (or use ``with``) to release the connection."""

    def __init__(self, raw: N.RawResponse, url: str, handle: int | None = None, link: _TokenLink | None = None):
        self.status_code = raw.status
        self.reason_phrase = raw.reason
        self.version = raw.version
        self.headers = Headers(raw.headers)
        self.url = url
        self._content: bytes | None = None if handle is not None else raw.body
        self._handle = handle
        self._gen = N.generation()
        self._buf: bytearray | None = None
        self._link = link
        self._lock = threading.Lock()

    # -- status ---------------------------------------------------------------------------
    @property
    def is_success(self) -> bool:
        return 200 <= self.status_code <= 299

    def ensure_success(self) -> HttpResponse:
        if not self.is_success:
            raise HttpStatusError(self.status_code, self.reason_phrase, self.url)
        return self

    # -- body -----------------------------------------------------------------------------
    @property
    def content(self) -> bytes:
        """The whole body (reads the rest of a streamed response)."""
        if self._content is None:
            self._content = b"".join(self.iter_bytes())
        return self._content

    @property
    def charset(self) -> str | None:
        ctype = self.headers.get("content-type") or ""
        for part in ctype.split(";")[1:]:
            k, _, v = part.strip().partition("=")
            if k.lower() == "charset":
                return v.strip('"') or None
        return None

    @property
    def text(self) -> str:
        return self.content.decode(self.charset or "utf-8", "replace")

    def json(self) -> Any:
        return _json.loads(self.content)

    def read(self, size: int = 65536, token: CancellationToken | None = None) -> bytes:
        """Read up to ``size`` bytes of a streamed body; ``b""`` at the end."""
        if self._handle is None:
            data, self._content = (self._content or b""), b""
            return data
        buf = self._buf
        if buf is None or len(buf) < size:
            buf = self._buf = bytearray(size)
        got = self.readinto(memoryview(buf)[:size], token)
        return bytes(memoryview(buf)[:got])

    def readinto(self, buffer: Any, token: CancellationToken | None = None) -> int:
        """Read into a writable buffer (bytearray, memoryview, mmap, numpy array); returns the
        number of bytes written, 0 at the end. No intermediate copy."""
        if self._handle is None:
            data = self.read(len(buffer))
            memoryview(buffer).cast("B")[:len(data)] = data
            return len(data)
        N.check_generation(self._gen, "streamed response")
        view = memoryview(buffer).cast("B")
        if view.readonly:
            raise TypeError("readinto() needs a writable buffer")
        n = len(view)
        if n == 0:
            return 0
        target = (N.C.c_char * n).from_buffer(view)
        link = _TokenLink(token)
        try:
            with self._lock:
                if self._handle is None:
                    return 0
                got = N.lib().fh_resp_read(self._handle, N.C.addressof(target), n, link.cts)
        finally:
            del target
            link.close()
        if got == N.READ_CANCELED:
            raise OperationCanceledError(token=token)
        if got < 0:
            raise HttpRequestError("error while reading the response body")
        return got

    def read_async(self, size: int = 65536, token: CancellationToken | None = None) -> Task[bytes]:
        return Task.run(self.read, size, token)

    def iter_bytes(self, chunk_size: int = 65536, token: CancellationToken | None = None) -> Iterator[bytes]:
        while chunk := self.read(chunk_size, token):
            yield chunk

    def close(self) -> None:
        with self._lock:
            handle, self._handle = self._handle, None
        if handle is not None and self._gen == N.generation():
            N.lib().fh_free(handle)
        if self._link is not None:
            self._link.close()
            self._link = None

    def __enter__(self) -> HttpResponse:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:  # noqa: BLE001 - interpreter shutdown
            pass

    def __repr__(self) -> str:
        return f"<HttpResponse {self.status_code} {self.reason_phrase} {self.url}>"


class HttpClient:
    """System.Net.Http.HttpClient (SocketsHttpHandler), compiled with NativeAOT.

    Thread-safe: share one client. Sync calls block the calling thread (the GIL is released);
    ``*_async`` calls return flpit Tasks completed from .NET's thread pool, so no Python thread
    waits while a request is in flight. ``timeout`` covers the whole request, including the body
    unless ``stream=True`` (then it ends with the headers, as in .NET).
    """

    def __init__(self, base_address: str = "", *, timeout: float | None = 100.0,
                 max_connections_per_server: int | None = None, allow_auto_redirect: bool = True,
                 automatic_decompression: bool = True, default_request_headers: Any = None) -> None:
        self.base_address = base_address
        self.default_request_headers = Headers(default_request_headers)
        self._closed = False
        self._gen = N.generation()
        self._h = N.lib().fh_client_new(max_connections_per_server or 2**31 - 1, float(timeout or 0.0),
                                      int(allow_auto_redirect), int(automatic_decompression))
        if not self._h:
            raise ValueError("invalid HttpClient settings")

    # -- core -----------------------------------------------------------------------------
    def _prepare(self, method: str, url: str, headers: Any, content: Any, text: str | None, json: Any,
                 form: Any, content_type: str | None) -> tuple[tuple, str]:
        if self._closed:
            raise RuntimeError("HttpClient is closed")
        N.check_generation(self._gen, "HttpClient")
        full = urljoin(self.base_address, url) if self.base_address else url
        pairs = self.default_request_headers.copy()
        if headers is not None:
            for name in Headers(headers):
                pairs.remove(name)
            pairs.extend(headers)
        body: bytes | None = None
        if json is not None:
            body, content_type = _json.dumps(json, separators=(",", ":")).encode(), content_type or "application/json; charset=utf-8"
        elif form is not None:
            body = urlencode(list(form.items()) if isinstance(form, Mapping) else list(form)).encode()
            content_type = content_type or "application/x-www-form-urlencoded"
        elif text is not None:
            body, content_type = text.encode(), content_type or "text/plain; charset=utf-8"
        elif content is not None:
            body = content.read() if hasattr(content, "read") else bytes(content)
        if content_type is not None and "content-type" not in pairs:
            pairs.add("Content-Type", content_type)
        m, u, h = method.upper().encode() if method.upper() in _KNOWN else method.encode(), full.encode(), \
            N.encode_headers(pairs.items())
        return (self._h, m, len(m), u, len(u), h, len(h), body, -1 if body is None else len(body)), full

    def send(self, method: str, url: str, *, headers: Any = None, content: Any = None, text: str | None = None,
             json: Any = None, form: Any = None, content_type: str | None = None,
             token: CancellationToken | None = None, stream: bool = False) -> HttpResponse:
        """Send a request and wait for the response."""
        if token is not None:
            token.throw_if_cancellation_requested()
        args, full = self._prepare(method, url, headers, content, text, json, form, content_type)
        link = _TokenLink(token)
        handle = N.lib().fh_send(*args, int(stream), link.cts)
        return self._finish(handle, full, token, link, stream)

    def send_async(self, method: str, url: str, *, headers: Any = None, content: Any = None,
                   text: str | None = None, json: Any = None, form: Any = None, content_type: str | None = None,
                   token: CancellationToken | None = None, stream: bool = False) -> Task[HttpResponse]:
        """Start a request; the Task completes from .NET's thread pool."""
        tcs: TaskCompletionSource[HttpResponse] = TaskCompletionSource()
        if token is not None and token.is_cancellation_requested:
            tcs.set_canceled(token)
            return tcs.task
        try:
            args, full = self._prepare(method, url, headers, content, text, json, form, content_type)
        except BaseException as e:  # noqa: BLE001
            tcs.set_exception(e)
            return tcs.task
        link = _TokenLink(token)

        def fail(e: BaseException) -> None:
            if isinstance(e, OperationCanceledError):
                tcs.try_set_canceled(token)
            else:
                tcs.try_set_exception(e)

        def done(handle: int) -> None:
            try:
                raw = N.read_response(handle)
                if raw.deferred < 0 or raw.error_kind or stream:
                    tcs.try_set_result(self._finish_ready(handle, raw, full, token, link, stream))
                    return
                # Large body: second native step reads it straight into its final bytes object.
                L = N.lib()
                dest = N.BodyBuffer(raw.deferred)

                def body_done(result: int) -> None:
                    try:
                        _check_body_read(result, dest.n, token)
                        raw.body = dest.value()
                        tcs.try_set_result(HttpResponse(raw, full))
                    except BaseException as e:  # noqa: BLE001
                        fail(e)
                    finally:
                        L.fh_free(handle)
                        link.close()

                uid2 = N.register_pending(body_done, dest, handle_result=False)
                L.fh_resp_read_into_async(handle, dest.address, dest.n, uid2)
            except BaseException as e:  # noqa: BLE001
                fail(e)

        uid = N.register_pending(done, args)  # args keep the request buffers alive until copied
        N.lib().fh_send_async(*args, int(stream), link.cts, uid)
        return tcs.task

    @staticmethod
    def _finish(handle: int, url: str, token: CancellationToken | None, link: _TokenLink, stream: bool) -> HttpResponse:
        L = N.lib()
        raw = N.read_response(handle)
        if raw.error_kind:
            L.fh_free(handle)
            link.close()
            _raise_for(raw, token)
        if stream:
            return HttpResponse(raw, url, handle, link)
        try:
            if raw.deferred >= 0:
                dest = N.BodyBuffer(raw.deferred)
                _check_body_read(L.fh_resp_read_into(handle, dest.address, dest.n), dest.n, token)
                raw.body = dest.value()
        finally:
            L.fh_free(handle)
            link.close()
        return HttpResponse(raw, url)

    @staticmethod
    def _finish_ready(handle: int, raw: N.RawResponse, url: str, token: CancellationToken | None,
                      link: _TokenLink, stream: bool) -> HttpResponse:
        L = N.lib()
        if raw.error_kind:
            L.fh_free(handle)
            link.close()
            _raise_for(raw, token)
        if stream:
            return HttpResponse(raw, url, handle, link)
        L.fh_free(handle)
        link.close()
        return HttpResponse(raw, url)

    # -- verbs ----------------------------------------------------------------------------
    def get(self, url: str, **kw: Any) -> HttpResponse:
        return self.send("GET", url, **kw)

    def head(self, url: str, **kw: Any) -> HttpResponse:
        return self.send("HEAD", url, **kw)

    def options(self, url: str, **kw: Any) -> HttpResponse:
        return self.send("OPTIONS", url, **kw)

    def post(self, url: str, **kw: Any) -> HttpResponse:
        return self.send("POST", url, **kw)

    def put(self, url: str, **kw: Any) -> HttpResponse:
        return self.send("PUT", url, **kw)

    def patch(self, url: str, **kw: Any) -> HttpResponse:
        return self.send("PATCH", url, **kw)

    def delete(self, url: str, **kw: Any) -> HttpResponse:
        return self.send("DELETE", url, **kw)

    def get_async(self, url: str, **kw: Any) -> Task[HttpResponse]:
        return self.send_async("GET", url, **kw)

    def post_async(self, url: str, **kw: Any) -> Task[HttpResponse]:
        return self.send_async("POST", url, **kw)

    def put_async(self, url: str, **kw: Any) -> Task[HttpResponse]:
        return self.send_async("PUT", url, **kw)

    def patch_async(self, url: str, **kw: Any) -> Task[HttpResponse]:
        return self.send_async("PATCH", url, **kw)

    def delete_async(self, url: str, **kw: Any) -> Task[HttpResponse]:
        return self.send_async("DELETE", url, **kw)

    # -- helpers (raise HttpStatusError on non-2xx) ----------------------------------------
    def get_bytes(self, url: str, **kw: Any) -> bytes:
        return self.get(url, **kw).ensure_success().content

    def get_string(self, url: str, **kw: Any) -> str:
        return self.get(url, **kw).ensure_success().text

    def get_json(self, url: str, **kw: Any) -> Any:
        return self.get(url, **kw).ensure_success().json()

    def get_bytes_async(self, url: str, **kw: Any) -> Task[bytes]:
        async def go() -> bytes:
            return (await self.get_async(url, **kw)).ensure_success().content
        return Task.run(go)

    def get_string_async(self, url: str, **kw: Any) -> Task[str]:
        async def go() -> str:
            return (await self.get_async(url, **kw)).ensure_success().text
        return Task.run(go)

    def get_json_async(self, url: str, **kw: Any) -> Task[Any]:
        async def go() -> Any:
            return (await self.get_async(url, **kw)).ensure_success().json()
        return Task.run(go)

    # -- lifetime -------------------------------------------------------------------------
    def close(self) -> None:
        """Dispose the client: in-flight requests fail, new ones raise RuntimeError. The native
        handle stays valid until the object is collected, so a send racing with close fails cleanly."""
        if not self._closed:
            self._closed = True
            if self._gen == N.generation():
                N.lib().fh_client_dispose(self._h)

    def __del__(self) -> None:
        h = getattr(self, "_h", None)
        if h and getattr(self, "_gen", -1) == N.generation():
            self._h = None
            try:
                N.lib().fh_free(h)   # releases the handle only; in-flight requests keep the client alive
            except Exception:  # noqa: BLE001 - interpreter shutdown
                pass

    def __enter__(self) -> HttpClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


_KNOWN = frozenset({"GET", "HEAD", "POST", "PUT", "DELETE", "OPTIONS", "TRACE", "PATCH", "CONNECT"})
