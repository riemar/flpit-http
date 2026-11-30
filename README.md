# flpit-http

.NET's `System.Net.Http.HttpClient` (`SocketsHttpHandler`) for Python and [flpit](https://github.com/riemar/flpit),
compiled with **NativeAOT** into one 6 MB native library and bound with `ctypes`. There's no .NET runtime to install
and no pythonnet.

- **Sync API that is safe to share across threads.** Calls block the calling thread with the GIL released.
  There's no event loop.
- **Async API returning flpit `Task`s.** Results are completed from .NET's thread pool, so no Python thread
  waits while a request is in flight.
- **flpit `CancellationToken`s cancel a request in any phase:** connecting, waiting for a free connection,
  waiting for headers, reading the body, and streamed reads.
- **.NET's HTTP behaviour:**
  - `timeout` covers the whole request, including the wait for a free connection and the body.
  - Redirects are followed, with 307/308 keeping the method and body.
  - Response bodies are decompressed automatically.
  - Repeated headers such as `Set-Cookie` are all kept.
  - Malformed header names and values are rejected before anything is sent.
  - Response parsing is strict.
- **Works on free-threaded Python:** 3.14t and 3.15t, and the GIL stays off.

```python
from flpit.http import HttpClient

with HttpClient("https://api.example.com", timeout=10) as client:
    user = client.get_json("/users/1")
    r = client.post("/items", json={"name": "widget"}).ensure_success()
    print(r.status_code, r.headers.get("location"))
```

> **This is .NET.** flpit-http is .NET's own `HttpClient`, and the code reads almost exactly like C#. Python adds
> about 35 µs per request on top. On small requests under heavy concurrency, the same code in C# runs about twice
> as fast; see [flpit-http and .NET](#flpit-http-and-net).

## Install

```bash
uv add flpit-http            # once published; until then:
uv pip install dist/flpit_http-0.1.0-py3-none-linux_x86_64.whl
```

The package installs as `flpit.http`, next to `flpit` (flpit uses `pkgutil.extend_path`, like `flpit.stoop`).

**Runtime requirements:**
- Linux x86-64 with glibc.
- OpenSSL 3 (`libssl.so.3`), zlib, and on Ubuntu-built libraries also brotli. These are the usual system
  libraries.

The library in `src/flpit/http/_lib/` was built with Ubuntu 24.04's .NET 10 SDK. CI builds its own with Microsoft's
SDK. Other platforms need their own build (see [Building the native library](#building-the-native-library)).

## Usage

```python
from flpit.http import HttpClient, HttpStatusError, HttpTimeoutError, InvalidHeaderError, HttpRequestError
from flpit.task import CancellationTokenSource, OperationCanceledError, Task

client = HttpClient(
    "https://example.com",            # base address; relative URLs resolve against it (urljoin)
    timeout=30,                       # seconds, whole request; None = infinite
    max_connections_per_server=64,    # default: unlimited (.NET default)
    allow_auto_redirect=True,         # up to 50 hops; after that the last 3xx is returned
    automatic_decompression=True,     # gzip, deflate, brotli
    default_request_headers={"User-Agent": "my-app/1.0"},
)

# Requests: send(method, url, ...) plus get/head/options/post/put/patch/delete.
r = client.get("/search?q=x", headers={"Accept": "application/json"})
client.post("/items", json={"a": 1})                       # application/json; charset=utf-8
client.post("/form", form=[("a", "1"), ("a", "2")])        # application/x-www-form-urlencoded
client.post("/notes", text="hello")                        # text/plain; charset=utf-8
client.put("/blob", content=open("file.bin", "rb"), content_type="application/octet-stream")

# Responses
r.status_code, r.reason_phrase, r.version, r.is_success
r.headers.get("content-type"), r.headers.get_all("set-cookie")
r.content, r.text, r.json()
r.ensure_success()                                         # raises HttpStatusError for non-2xx

# Helpers that raise HttpStatusError for non-2xx
client.get_json("/x"), client.get_string("/x"), client.get_bytes("/x")

# Async: flpit Tasks
async def main():
    pages = await Task.when_all([client.get_json_async(f"/page/{i}") for i in range(100)])
    r = await client.post_async("/items", json={"a": 1})
Task.run(main).result()

# Cancellation, in any phase
cts = CancellationTokenSource()
cts.cancel_after(2.0)
try:
    client.get("/slow", token=cts.token)
except OperationCanceledError:
    ...

# Streaming: the timeout ends with the headers; close (or `with`) to release the connection.
with client.get("/big", stream=True) as r:
    for chunk in r.iter_bytes(65536):
        ...
with client.get("/big.iso", stream=True) as r, open("big.iso", "wb") as f:
    buf = memoryview(bytearray(1 << 20))
    while n := r.readinto(buf):            # no intermediate copy
        f.write(buf[:n])
```

**Errors:**

| Exception | When |
|---|---|
| `HttpRequestError` | Connection, TLS, protocol or I/O failure |
| `HttpTimeoutError` (subclass of `HttpRequestError` and `TimeoutError`) | `timeout` elapsed |
| `HttpStatusError` (subclass of `HttpRequestError`) | `ensure_success()` / `get_*` on a non-2xx status |
| `InvalidHeaderError` (subclass of `ValueError`) | Header name or value rejected before sending |
| `flpit.task.OperationCanceledError` | The token was cancelled |
| `ForkedProcessError` (subclass of `RuntimeError`) | A client or streamed response from before `fork()` used in the child |

**Worth knowing:**
- **No cookie jar.** `Set-Cookie` headers are returned, never stored.
- **Typed headers are re-serialised by .NET.** `Accept: a;q=0.9` is sent as `a; q=0.9`.
- **Proxies come from `HTTP_PROXY`, `HTTPS_PROXY` and `NO_PROXY`,** as .NET does on Linux. TLS trust comes from the
  system store, and `SSL_CERT_FILE` / `SSL_CERT_DIR` are honoured.
- **Memory.** The library runs its own .NET garbage collector. By default it sets `DOTNET_GCgen0size=400000`
  (hex, 4 MiB) before loading, which keeps the extra memory around +25 MB instead of about +150 MB. Set your own
  `DOTNET_GC*` variables before importing `flpit.http` to override; values are hex without `0x`.
- **Threads:** async requests add one Python thread for the whole process (`flpit-http-completions`), plus .NET's own
  thread pool. That thread only reads finished responses and completes their Tasks; both `await` and
  `continue_with` continuations run on flpit workers.

## Performance

Measured on this machine: 2 vCPUs, the earlier flpit-stoop test server pinned to CPU 1 and each client in a fresh
process on CPU 0, Python 3.13, the median of 5 trials. `bench/run.py` now runs against the Kestrel test server in
`server/` instead (see [Tests](#tests)), with clients and server on separate halves of the CPUs (8 CPUs: 0–3 and
4–7; `CLIENT_CPUS` and `SERVER_CPUS` override). These tables will be redone with it.

| small GET (128 B), Python 3.13 | flpit.http | urllib3 | httpx | requests | flpit.http async | httpx async | aiohttp |
|---|---:|---:|---:|---:|---:|---:|---:|
| 1 at a time, req/s | **7,412** | 4,357 | 3,264 | 1,892 | 4,804 | 1,026 | 6,051 |
| 16 concurrent, req/s | **15,805** | 5,182 | 1,989 | 2,305 | 11,572 | 744 | 10,819 |
| 64 concurrent, req/s | **14,089** | 4,953 | 2,131 | 1,923 | 12,034 | 615 | 11,612 |
| 256 concurrent, req/s | 11,761 | 4,491 | 1,825 | 2,128 | **13,541** | 437 | 10,004 |
| client CPU per request, 64 concurrent | **70 µs** | 201 µs | 467 µs | 514 µs | 83 µs | 1,605 µs | 85 µs |

The httpx and requests columns, and the httpx async column, come from the previous full run; the library changes
since then don't affect them.

On free-threaded 3.14t: flpit.http does 12,762 req/s sync and 10,226 async at 16 concurrent, and 9,625 sync and
11,374 async at 64 concurrent.

One at a time, POST of a small JSON body: flpit.http 5,141 req/s, urllib3 2,598, aiohttp 3,354. Upload of 1 MB:
flpit.http 768, urllib3 779, aiohttp 914.

**Download of 1 MB:**

| | flpit.http | flpit.http async | urllib3 | aiohttp |
|---|---:|---:|---:|---:|
| 1 at a time, req/s | **1,467** | 974 | 903 | 873 |
| 16 concurrent, req/s | 2,135 | **2,198** | 2,028 | 1,992 |
| client CPU per request, 1 at a time | **484 µs** | 670 µs | 627 µs | 771 µs |

**Download of 1 GB** (each the median of 3 runs):

| | flpit.http | urllib3 |
|---|---|---|
| `content`, with `Content-Length` | **1.28 GB/s, peak 1.05 GB** | 0.46 GB/s, peak 1.6 GB |
| `content`, chunked or decompressed | **0.49 GB/s, peak 2.1 GB** | 0.40 GB/s, peak 2.1 GB |
| `iter_bytes(65536)` | 3.59 GB/s, 38 MB | 3.95 GB/s, 37 MB |
| `readinto()`, one reused 1 MB buffer | **3.84 GB/s, 38 MB** | 3.32 GB/s, 37 MB |

**How bodies are read:**
- **A buffered body with a known length of 256 KiB or more** is read by .NET straight into its final `bytes` object.
  Python allocates it uninitialised, and async does this as a second step through the completion queue. So the
  peak is the body itself.
- **A body of unknown length** is collected natively in segments, then copied once into its `bytes`.
- **For anything big, stream it:** `iter_bytes` or `readinto` keep memory flat, and `readinto` writes straight into
  your buffer (a `bytearray`, `memoryview`, `mmap` or numpy array).

## flpit-http and .NET

flpit-http doesn't imitate .NET's `HttpClient`: it *is* that `HttpClient`, compiled into the wheel. flpit gives
Python .NET's programming model (`Task`, `CancellationToken`, `HttpClient`). The interpreter still sets the speed
limit, and the numbers below show where that limit sits.

### The same code, twice

```python
# Python, flpit-http
from flpit.http import HttpClient
from flpit.task import CancellationTokenSource, Task

with HttpClient("https://api.example.com", timeout=10) as client:
    user = client.get_json("/users/1")
    r = client.post("/items", json={"name": "widget"})
    r.ensure_success()

    cts = CancellationTokenSource()
    cts.cancel_after(2.0)
    page = client.get_string("/slow", token=cts.token)

    async def all_pages():
        return await Task.when_all([client.get_string_async(f"/page/{i}") for i in range(100)])
    pages = Task.run(all_pages).result()
```

```csharp
// C#, .NET 10
using System.Net.Http.Json;

using var client = new HttpClient
{
    BaseAddress = new Uri("https://api.example.com"),
    Timeout = TimeSpan.FromSeconds(10),
};

var user = await client.GetFromJsonAsync<User>("/users/1");
var r = await client.PostAsJsonAsync("/items", new { name = "widget" });
r.EnsureSuccessStatusCode();

using var cts = new CancellationTokenSource(TimeSpan.FromSeconds(2));
var page = await client.GetStringAsync("/slow", cts.Token);

var pages = await Task.WhenAll(Enumerable.Range(0, 100).Select(i => client.GetStringAsync($"/page/{i}")));

record User(int Id, string Name);
```

| flpit-http | .NET |
|---|---|
| `HttpClient(base, timeout=10)` | `new HttpClient { BaseAddress = …, Timeout = … }` |
| `get_json`, `get_string`, `get_bytes` | `GetFromJsonAsync`, `GetStringAsync`, `GetByteArrayAsync` |
| `post(…, json=…)` | `PostAsJsonAsync` |
| `ensure_success()` | `EnsureSuccessStatusCode()` |
| `send(…, stream=True)` | `SendAsync(…, HttpCompletionOption.ResponseHeadersRead)` |
| `*_async` returning a flpit `Task` | `*Async` returning a `Task` |
| `Task.when_all`, `Task.run` | `Task.WhenAll`, `Task.Run` |
| `CancellationTokenSource().cancel_after(2.0)` | `new CancellationTokenSource(TimeSpan.FromSeconds(2))` |
| `OperationCanceledError` / `HttpTimeoutError` | `OperationCanceledException` / `TaskCanceledException` (inner `TimeoutException`) |

### The same request, measured

Same echo server, same machine (2 vCPUs, server pinned to one core, client to the other). Each client gets exactly
one core, so CPU per request sets the ceiling. Median of 5 runs.

| small GET (128 B) | C#, .NET 10 | flpit-http, Python 3.13 | flpit-http, 3.14t | C# advantage |
|---|---:|---:|---:|---|
| 1 at a time | 7,493–8,060 req/s | 7,553 req/s | 6,483 req/s | none: the server sets the pace |
| 16 concurrent | 17,854 req/s · 55 µs | 16,731 req/s · 59 µs | 12,366 req/s · 81 µs | ~1.1× (3.14t: 1.4×) |
| 64 concurrent | 22,359–24,485 req/s · 41–45 µs | 14,896 req/s · 67 µs | 10,598 req/s · 93 µs | ~1.6× (3.14t: 2.2×) |
| 256 concurrent | 25,017–28,879 req/s · 35–40 µs | 14,207 req/s · 70 µs | 12,937 req/s · 74 µs | ~2× |

The µs figures are client CPU per request. The 256-concurrent flpit-http figures come from the async API.

| 1 MB GET | C#, pooled buffers | C#, a new `byte[]` per request | flpit-http, Python 3.13 |
|---|---:|---:|---:|
| 1 at a time | 1,552 req/s | 839 req/s | 1,579 req/s |
| 16 concurrent | 2,371 req/s | 1,310 req/s | 2,419 req/s |

**What it means:**
- **Small requests: Python costs about 35 µs per request** on 3.13, and about 50 µs on free-threaded 3.14t. That's
  building the request, the response objects and the Task machinery. Below about 16 concurrent requests it
  barely shows; with 256 in flight, C# does twice the work on the same core.
- **Large bodies: Python costs nothing measurable,** because the bytes never pass through Python code. flpit-http
  matches the best hand-written C# and beats the obvious C# (a new array per request lands on .NET's large-object
  heap; flpit-http writes into Python-owned memory instead).

### Without Python at all

The same `HttpClient`, published as a standalone NativeAOT program, against the leanest comparable Python setup.
Both use the system's OpenSSL.

| one HTTPS-capable GET, from nothing | on disk | startup + request |
|---|---:|---:|
| .NET NativeAOT program | **5.6 MB, one file** | **6 ms** |
| Ubuntu's Python 3.12 packages + urllib3 | 31.1 + 0.6 MB | 71 ms |
| standalone CPython 3.14 + urllib3 | ~84–112 MB | n/a |

Python doing nothing at all already took 13 ms. The 71 ms was measured on Python 3.13.

### Moving over

The code above shows how small the step is. Where Python is still needed (numpy, pandas, a trained model), keep
it and call it from .NET with [CSnakes](https://github.com/tonybaloney/CSnakes), with coarse calls such as "run this
batch". [Explore .NET](https://riemar.github.io/flpit/dotnet/) in flpit's docs lists where to start.

## How it runs inside Python

Three rules, from measuring the .NET runtime embedded in CPython:

1. **.NET threads never call into Python.** Async completions go onto a queue in the native library. One
   long-lived Python thread (`flpit-http-completions`) waits on it with the GIL released and takes up to 256
   completions per call, then completes the flpit Tasks; awaiting code resumes on flpit workers.
   - A .NET thread calling into Python makes CPython create and destroy a Python thread state for every call. On
     free-threaded 3.14t that costs about 275 µs per completion.
   - Batching took async on 3.14t from 2,500 to 11,000 req/s at 64 concurrent, and from 400 to 90 µs of CPU per
     request.
   - It also means nothing can call into a Python that is shutting down.
2. **Fork-safe.**
   - Once the .NET thread pool has run, a forked child hangs on its first .NET call. So nothing loads until the
     first request.
   - A child forked after that loads a private copy of the library, with a fresh runtime started after the fork.
     That takes about 16 ms on first use.
   - Clients and streamed responses created before the fork raise `ForkedProcessError` in the child. Create
     clients in each worker, for example in gunicorn's `post_fork`.
3. **One .NET runtime per process.** The library is loaded once and shared by every `HttpClient`. Each NativeAOT
   library brings its own runtime, garbage collector and thread pool; a second one cost another 1.9 MB and 4
   threads. Any further .NET-backed flpit extension should go into the same native library, not ship its own.

## Tests

The suite (753 tests) runs against a test server in `server/` (an ASP.NET Core minimal API on Kestrel, in its own
process or container), plus a raw socket server that misbehaves on purpose.

- **Matrix:**
  - methods × bodies × APIs (sync, async, coroutine, stream);
  - paths × query strings (unicode, percent-encoding, duplicates, 6 KB);
  - header cases × APIs;
  - 2,000 seeded random combinations.
- **Responses:** sizes from 0 B to 20 MB, buffered and streamed, and around the 256 KiB threshold for reading
  bodies straight into `bytes`; `readinto`; large bodies cut short or stalling past the timeout; gzip and deflate; charsets; typed JSON; forms;
  multipart; status codes; repeated and large headers; 500 header lines.
- **Redirects:** 301, 302, 303, 307 and 308, including a redirect loop.
- **Faults:** truncated bodies, connection resets, garbage, bad chunked framing, trailers, bodies ending with the
  connection, HTTP/1.0, 100-continue, stale keep-alive connections, bad gzip.
- **Timeouts and cancellation:** timeout while waiting for headers, a slow body or a free connection;
  cancellation before sending, during headers, during the body and during streamed reads; partly read streams
  free their connection; cancelled connections are not reused.
- **Hammers:**
  - 64 threads with random requests and integrity checks;
  - 5 × 1,000 overlapping Tasks with no extra Python threads;
  - 30% random cancellation with no innocent failures;
  - exiting with 3,000 requests in flight, abandoned clients, and closing a client while other threads are sending.
- **fork():** a child forked after use gets a fresh runtime, sync and async; a pre-fork client raises
  `ForkedProcessError` in the child; forking before any use works; a grandchild fork works.
- **`test_protocol.py`:** a port of dotnet/runtime's `HttpProtocolTests.cs` (HTTP/1.1 parts) covering status
  lines, versions, line endings, chunked sizes and method casing.

```bash
uv sync --group test
uv run pytest -q                    # HAMMER_SECONDS=10 controls hammer length
```

The test server comes from one of three places (`tests/testserver.py`), in this order:

- `FLPIT_HTTP_TEST_SERVER=http://host:port`: a server that's already running, for example the container;
- the .NET SDK: `server/` is published once to `server/out/` and started locally;
- Docker: the image from `server/Dockerfile` is built and run.

```bash
docker build -t flpit-http-testserver server/
docker run -d --rm -p 127.0.0.1:8765:8080 flpit-http-testserver
FLPIT_HTTP_TEST_SERVER=http://127.0.0.1:8765 uv run pytest -q
```

No secrets and no private dependencies are needed. The server is independent of the Python under test, so the
client can be any Python from 3.12 up:

```bash
for py in 3.12 3.13 3.14 3.14t 3.15 3.15t; do
  UV_PROJECT_ENVIRONMENT=.venvs/$py uv run --python $py --group test pytest -q
done
```

## CI

`.github/workflows/ci.yml` has three jobs:
1. **native** builds the NativeAOT library with Microsoft's .NET 10 SDK.
2. **test** runs the suite on 3.12, 3.13, 3.14 and 3.14t, plus 3.15 and 3.15t allowed to fail until 3.15 is
   final. The free-threaded jobs also check that the GIL stays off.
3. **wheel** builds the wheel and installs it into clean 3.12 and 3.14t environments.

**3.13t is excluded.** flpit's dependency msgspec refuses to build for free-threaded 3.13; free-threading is only
supported from 3.14 (PEP 779).

**No secrets needed.** The test job builds `server/` into a container and runs the suite against it.

## Building the native library

```bash
python scripts/build_native.py              # needs the .NET 10 SDK with NativeAOT, plus clang or gcc
python scripts/build_native.py --offline    # Ubuntu's source-built SDK: compiler from /usr/lib/dotnet/library-packs
python scripts/build_native.py --rid linux-arm64
uv build --wheel                            # wheel tagged py3-none-<platform>, from the tree (uses _lib/)
uv build                                    # sdist + wheel built from it: compiles the library (needs the SDK);
                                            #   FLPIT_HTTP_NATIVE_BUILD_ARGS=--offline for Ubuntu's SDK
```

On Ubuntu 24.04: `apt install dotnet-sdk-10.0 dotnet-sdk-aot-10.0 clang`. NativeAOT can't cross-compile between
operating systems, so macOS and Windows libraries have to be built on those systems. The C interface (`fh_*`
exports, `native/Exports.cs`) is versioned by `fh_abi_version`, and the Python side refuses a mismatched library.

## Limitations (0.1)

- **Prebuilt for Linux x86-64 only.** macOS and Windows builds should work from the same sources but are untested.
- **HTTP/1.1 only.** HTTP/2 isn't switched on yet; `SocketsHttpHandler` supports it.
- **Request bodies are buffered,** including file objects. There's no streaming upload.
- **No per-request timeout.** `timeout` is set per client; use a token for per-call deadlines.
- **`HttpResponse.read_async` is a blocking read run on a pool thread.**

## Layout

```
src/flpit/http/        Python package (ctypes binding, client, errors) + _lib/ native library
native/                C# sources for the NativeAOT library (C ABI over HttpClient)
scripts/build_native.py
server/                test and benchmark server: ASP.NET Core minimal API (Program.cs) + Dockerfile
tests/                 server starter, fault server, matrix / behaviour / hammer / .NET protocol tests
bench/                 run.py (orchestrator) + client.py (one benchmark cell per process)
examples/quickstart.py
hatch_build.py         wheel hook: platform tag, builds the library if missing
```

<!-- riemar's section: written and maintained by riemar only. Theo (and any other session) doesn't edit between these markers. -->
## A note from riemar

All the code in this repository was produced by Theo Wire under my guidance.

Theo is a named Claude session (Claude Opus 5.5) with a narrow focus on flpit-http.
Sessions don't remember anything on their own, so Theo keeps notes in a persistence layer
of its own, and the next session with the same name picks up the work from there.
Other named, specialized sessions support Theo on topics outside his focus.

My role is the architect: I set the goals, the constraints and the design decisions,
and I review the design and the results. The code is backed by a test suite that runs
in CI on every supported Python version, including a port of .NET's HTTP/1.1 protocol tests.
<!-- end of riemar's section -->

## License

flpit-http is MIT licensed (`LICENSE`). The native library contains the .NET runtime and libraries (MIT,
.NET Foundation and Contributors) and third-party code they include, such as libunwind, plus zlib-ng and Brotli
in builds made with Microsoft's SDK. Their licenses and notices are in `THIRD-PARTY-NOTICES.txt`, which the wheel
and sdist both ship. When you update the .NET SDK, refresh that file from the matching
`dotnet/runtime` release branch (`LICENSE.TXT` and `THIRD-PARTY-NOTICES.TXT`).
