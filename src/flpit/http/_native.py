"""ctypes binding of the NativeAOT library (System.Net.Http.HttpClient with a C ABI).

Three process-level rules, from measuring the .NET runtime embedded in CPython:

* .NET threads never call into Python. Async completions go onto a native queue and one
  long-lived Python thread drains it in batches (fh_completions_wait releases the GIL while it
  waits). On free-threaded 3.14t a .NET thread calling into Python creates and destroys a
  Python thread state per call (~275 µs); a batch costs one ctypes call.
* fork(): once the .NET thread pool has run, a forked child hangs on its first .NET call. So
  nothing loads until first use, and a child forked after use loads a private copy of the
  library (a fresh runtime). Objects created before the fork raise in the child.
* One runtime per process: the library is loaded once (per fork generation), and shared by
  every HttpClient.
"""
from __future__ import annotations

import atexit
import ctypes as C
import os
import platform
import shutil
import struct
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

ABI_VERSION = 7
_NAMES = {"Linux": "flpit_http_native.so", "Darwin": "flpit_http_native.dylib", "Windows": "flpit_http_native.dll"}

# Embedded in a Python process, .NET's default GC budget (sized from the CPU cache) costs about
# 150 MB of RSS. A 4 MB gen0 budget keeps it near +25 MB. Read when the runtime starts; set your
# own DOTNET_GC* variables before the first request to override.
os.environ.setdefault("DOTNET_GCgen0size", "400000")  # hex: 4 MiB

P, I, D = C.c_void_p, C.c_int, C.c_double
BP = C.POINTER(C.c_ubyte)
ERR_NONE, ERR_HTTP, ERR_TIMEOUT, ERR_CANCELED, ERR_FORMAT = 0, 1, 2, 3, 4
READ_CANCELED, READ_FAILED = -1, -2
BATCH = 256


class ForkedProcessError(RuntimeError):
    """An HttpClient or streamed response created before fork() was used in the child."""


def library_path() -> Path:
    override = os.environ.get("FLPIT_HTTP_NATIVE_LIB")
    if override:
        return Path(override)
    name = _NAMES.get(platform.system())
    if name is None:
        raise ImportError(f"flpit.http: unsupported platform {platform.system()}")
    return Path(__file__).with_name("_lib") / name


def _bind(lib: C.CDLL) -> C.CDLL:
    lib.fh_abi_version.restype = I
    abi = lib.fh_abi_version()
    if abi != ABI_VERSION:
        raise ImportError(f"flpit.http: native library ABI {abi} != expected {ABI_VERSION}; rebuild it")
    lib.fh_client_new.restype, lib.fh_client_new.argtypes = P, [I, D, I, I]
    lib.fh_client_dispose.argtypes = [P]
    lib.fh_free.argtypes = [P]
    lib.fh_cts_new.restype = P
    lib.fh_cts_cancel.argtypes = [P]
    send = [P, C.c_char_p, I, C.c_char_p, I, C.c_char_p, I, C.c_char_p, I, I, P]
    lib.fh_send.restype, lib.fh_send.argtypes = P, send
    lib.fh_send_async.argtypes = send + [P]
    lib.fh_completions_wait.restype, lib.fh_completions_wait.argtypes = I, [C.POINTER(C.c_void_p), I, I]
    lib.fh_shutdown.restype, lib.fh_shutdown.argtypes = I, [I]
    lib.fh_resp_info.restype = I
    lib.fh_resp_info.argtypes = [P, C.POINTER(BP), C.POINTER(I), C.POINTER(BP), C.POINTER(I),
                                 C.POINTER(BP), C.POINTER(I), C.POINTER(I), C.POINTER(C.c_int64), C.POINTER(C.c_int64)]
    lib.fh_resp_gather.restype, lib.fh_resp_gather.argtypes = I, [P, P]
    lib.fh_resp_unpin.argtypes = [P]
    lib.fh_resp_read.restype, lib.fh_resp_read.argtypes = I, [P, P, I, P]
    lib.fh_resp_read_into.restype, lib.fh_resp_read_into.argtypes = C.c_int64, [P, P, C.c_int64]
    lib.fh_resp_read_into_async.argtypes = [P, P, C.c_int64, P]
    return lib


class _State:
    """The loaded library of this process (generation = fork generation)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.lib: C.CDLL | None = None
        self.generation = 0
        self.forked = False          # this process is a child forked after the parent used .NET
        self.pending: dict[int, tuple[Any, Any]] = {}
        self.ids = iter(range(1, 1 << 62))
        self.dispatcher: threading.Thread | None = None


_s = _State()


def lib() -> C.CDLL:
    """The library, loaded on first use (and freshly in a child forked after use)."""
    loaded = _s.lib
    if loaded is not None:
        return loaded
    with _s.lock:
        if _s.lib is None:
            path = library_path()
            if not path.exists():
                raise ImportError(f"flpit.http: native library not found at {path}. "
                                  "Build it with `python scripts/build_native.py` (needs the .NET 10 SDK).")
            if _s.forked:
                # The inherited runtime is unusable (its threads did not survive fork). A copy of the
                # file at another path loads as a separate image with its own runtime.
                fd, tmp = tempfile.mkstemp(prefix="flpit_http_native-", suffix=path.suffix)
                os.close(fd)
                try:
                    shutil.copyfile(path, tmp)
                    _s.lib = _bind(C.CDLL(tmp))
                finally:
                    os.unlink(tmp)
            else:
                _s.lib = _bind(C.CDLL(str(path)))
        return _s.lib


def generation() -> int:
    return _s.generation


def check_generation(gen: int, what: str) -> None:
    if gen != _s.generation:
        raise ForkedProcessError(f"this {what} was created before fork(); create a new one in the child process")


def _after_fork_in_child() -> None:
    if _s.lib is not None:
        _s.forked = True
    _s.lock = threading.Lock()
    _s.lib = None
    _s.generation += 1
    _s.pending = {}        # their Tasks belong to the parent
    _s.dispatcher = None   # threads do not survive fork


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)


def encode_headers(pairs: list[tuple[str, str]]) -> bytes:
    out = bytearray()
    for name, value in pairs:
        n, v = name.encode(), value.encode()
        out += struct.pack("<i", len(n)) + n + struct.pack("<i", len(v)) + v
    return bytes(out)


class RawResponse:
    __slots__ = ("status", "version", "reason", "headers", "body", "error", "error_kind", "deferred")

    def __init__(self) -> None:
        self.status = 0
        self.version = ""
        self.reason = ""
        self.headers: list[tuple[str, str]] = []
        self.body = b""
        self.error = ""
        self.error_kind = ERR_NONE
        self.deferred = -1      # >= 0: body of this length still to be read with read_into


def read_response(handle: int) -> RawResponse:
    """Copy a native response's status, headers, body and error into Python objects."""
    L = lib()
    meta, ml, body, bl, err, el, kind = BP(), I(), BP(), I(), BP(), I(), I()
    deferred, segmented = C.c_int64(), C.c_int64()
    r = RawResponse()
    r.status = L.fh_resp_info(handle, C.byref(meta), C.byref(ml), C.byref(body), C.byref(bl),
                              C.byref(err), C.byref(el), C.byref(kind), C.byref(deferred), C.byref(segmented))
    try:
        r.error_kind = kind.value
        r.deferred = deferred.value
        if kind.value:
            r.error = C.string_at(err, el.value).decode("utf-8", "replace")
            return r
        parts = C.string_at(meta, ml.value).decode("utf-8", "replace").split("\0")
        r.version, r.reason = parts[0], parts[1]
        r.headers = list(zip(parts[2:-1:2], parts[3::2]))
        if segmented.value >= 0:
            # Unknown-length body in native segments: one copy into its final bytes object.
            dest = BodyBuffer(segmented.value)
            if L.fh_resp_gather(handle, dest.address) != 0:
                r.error, r.error_kind = "could not gather the response body", ERR_HTTP
                return r
            r.body = dest.value()
        else:
            r.body = C.string_at(body, bl.value) if bl.value else b""
        return r
    finally:
        L.fh_resp_unpin(handle)


# -------------------------------------------------------------------------- async completions
def register_pending(callback: Any, keep_alive: Any = None, *, handle_result: bool = True) -> int:
    """Register ``callback(value)`` for one native async operation; ``keep_alive`` (request or
    destination buffers) lives until the completion arrives. ``value`` is a response handle
    (sends) or a result code (body reads). Starts the completion thread on first use."""
    L = lib()
    with _s.lock:
        uid = next(_s.ids)
        _s.pending[uid] = (callback, keep_alive, handle_result)
        if _s.dispatcher is None:
            t = threading.Thread(target=_drain, args=(L, _s.generation), name="flpit-http-completions", daemon=True)
            _s.dispatcher = t
            t.start()
    return uid


def _drain(L: C.CDLL, gen: int) -> None:
    pairs = (C.c_void_p * (2 * BATCH))()
    while gen == _s.generation:
        n = L.fh_completions_wait(pairs, BATCH, 1000)
        if n < 0:
            return
        for i in range(n):
            uid, value = pairs[2 * i], pairs[2 * i + 1]
            with _s.lock:
                entry = _s.pending.pop(uid, None)
            if entry is None:
                continue
            try:
                entry[0](value if entry[2] else C.c_ssize_t(value or 0).value)
            except BaseException:  # noqa: BLE001 - never let one completion stop the thread
                pass


@atexit.register
def _stop() -> None:
    if _s.lib is not None:
        _s.lib.fh_shutdown(0)


# -------------------------------------------------------------------------- body buffers
# Large bodies are read by .NET straight into the final ``bytes`` object: allocated uninitialised
# with PyBytes_FromStringAndSize(NULL, n) and filled before anyone else can see it (what CPython's
# own readers do). The data offset is checked once; if the check fails, a bytearray plus one copy
# is used instead.
_alloc = C.pythonapi.PyBytes_FromStringAndSize
_alloc.restype, _alloc.argtypes = C.py_object, [C.c_void_p, C.c_ssize_t]
_BYTES_OFFSET = sys.getsizeof(b"") - 1


def _probe() -> bool:
    try:
        b = _alloc(None, 8)
        C.memmove(id(b) + _BYTES_OFFSET, b"flpithtp", 8)
        return b == b"flpithtp"
    except Exception:  # noqa: BLE001
        return False


_IN_PLACE = _probe()


class BodyBuffer:
    """Destination for a deferred body: ``address`` to write ``n`` bytes, ``value()`` the result."""

    __slots__ = ("obj", "address", "n")

    def __init__(self, n: int) -> None:
        self.n = n
        if _IN_PLACE:
            self.obj: Any = _alloc(None, n)
            self.address = id(self.obj) + _BYTES_OFFSET
        else:
            self.obj = bytearray(n)
            self.address = C.addressof((C.c_char * n).from_buffer(self.obj)) if n else 0

    def value(self) -> bytes:
        return self.obj if _IN_PLACE else bytes(self.obj)


READ_INTO_CANCELED, READ_INTO_FAILED, READ_INTO_TIMEOUT = -1, -2, -3
