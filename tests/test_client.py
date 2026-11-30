"""flpit.http against the test server (server/, Kestrel) and the fault server.

Matrix (method x body x API, path x query, headers x API), seeded random combinations,
response handling, redirects, validation, transport faults, timeouts, cancellation in every
phase, connection-pool behaviour, and thread / Task / cancellation hammers.
"""
from __future__ import annotations

import hashlib
import os
import random
import threading
import time
from collections import Counter

import pytest

from cases import BODIES, HEADERS, METHODS, PATHS, QUERIES, check_echo, decode_echo
from conftest import wait_result
from flpit.http import Headers, HttpClient, HttpRequestError, HttpTimeoutError, InvalidHeaderError
from flpit.task import CancellationTokenSource, OperationCanceledError, Task
from payloads import det_bytes, encode_multipart

APIS = ["sync", "async", "coroutine", "stream"]
HAMMER_SECONDS = float(os.environ.get("HAMMER_SECONDS", "10"))


def _send(c: HttpClient, api: str, method: str, url: str, **kw) -> tuple[int, bytes]:
    if api == "sync":
        r = c.send(method, url, **kw)
        return r.status_code, r.content
    if api == "async":
        r = wait_result(c.send_async(method, url, **kw), 60)
        return r.status_code, r.content
    if api == "coroutine":
        async def go():
            r = await c.send_async(method, url, **kw)
            return r.status_code, r.content
        return wait_result(Task.run(go), 60)
    with c.send(method, url, stream=True, **kw) as r:
        return r.status_code, b"".join(r.iter_bytes(8191))


def run_case(c, api, method, path, query, header_case, body_case):
    (p, exp_path), (q, exp_q) = path, query
    c.default_request_headers.clear()
    h = Headers()
    header_case.apply(c.default_request_headers, h)
    status, raw = _send(c, api, method, p + q, headers=h, **body_case.make())
    assert status == 200, (status, raw[:200])
    if method == "HEAD":
        assert raw == b""
        return
    check_echo(decode_echo(raw), method=method, path=exp_path, query=exp_q, headers=header_case.expect, body=body_case)


@pytest.fixture(scope="module")
def client(server):
    with HttpClient(server, timeout=60) as c:
        yield c


# ---------------------------------------------------------------- matrix
@pytest.mark.parametrize("api", APIS)
@pytest.mark.parametrize("body", BODIES, ids=lambda b: b.name)
@pytest.mark.parametrize("method", METHODS)
def test_method_x_body_x_api(client, api, method, body):
    run_case(client, api, method, PATHS[0], QUERIES[0], HEADERS[0], body)


@pytest.mark.parametrize("query", QUERIES, ids=lambda q: q[0][:25] or "noq")
@pytest.mark.parametrize("path", PATHS, ids=lambda p: p[0][:30])
def test_path_x_query(client, path, query):
    run_case(client, "sync", "GET", path, query, HEADERS[0], BODIES[0])
    run_case(client, "async", "POST", path, query, HEADERS[1], BODIES[2])


@pytest.mark.parametrize("api", APIS)
@pytest.mark.parametrize("header", HEADERS, ids=lambda h: h.name)
def test_headers_x_api(client, header, api):
    run_case(client, api, "POST", PATHS[1], QUERIES[2], header, BODIES[4])


def test_random_combinations(client):
    rng = random.Random(1234)
    small = [b for b in BODIES if b.size_hint < 1_000_000]
    failures = []
    for i in range(2000):
        combo = (rng.choice(APIS), rng.choice(METHODS), rng.choice(PATHS), rng.choice(QUERIES),
                 rng.choice(HEADERS), rng.choice(small))
        try:
            run_case(client, *combo)
        except Exception as e:
            failures.append((i, combo[0], combo[1], combo[2][0][:30], combo[3][0][:20], combo[4].name, combo[5].name,
                             f"{type(e).__name__}: {e}"[:200]))
    assert not failures, "\n".join(map(str, failures[:30])) + f"\n... {len(failures)} failures"


# ---------------------------------------------------------------- responses
@pytest.mark.parametrize("n", [0, 1, 16_384, 1_000_000, 20_000_000])
@pytest.mark.parametrize("route", ["bytes", "stream"])
@pytest.mark.parametrize("api", APIS)
def test_response_body_sizes(client, n, route, api):
    status, data = _send(client, api, "GET", f"/{route}/{n}?seed=3&chunk=4096")
    assert status == 200 and hashlib.sha256(data).digest() == hashlib.sha256(det_bytes(n, 3)).digest()


def test_stream_read_async(client):
    with client.get("/stream/200000?chunk=999", stream=True) as r:
        parts = []
        while chunk := wait_result(r.read_async(5000)):
            parts.append(chunk)
    assert b"".join(parts) == det_bytes(200000)


@pytest.mark.parametrize("enc", ["gzip", "deflate", "identity"])
def test_content_encoding_decoded_and_headers_consistent(client, enc):
    r = client.get(f"/encoded/{enc}?n=30000")
    assert r.content == det_bytes(30000).hex().encode()[:30000]
    cl = r.headers.get_all("content-length")
    assert not cl or int(cl[0]) == len(r.content)


@pytest.mark.parametrize("charset,s", [("utf-8", "Grüße ✓ 世界"), ("latin-1", "Grüße"), ("utf-16", "Grüße ✓"), ("cp1252", "€uro")])
def test_text_honours_charset(client, charset, s):
    from urllib.parse import quote
    assert client.get_string(f"/text?charset={charset}&s={quote(s)}") == s


def test_typed_json_endpoints(client):
    r = client.post("/json/item", json={"itemId": 5, "name": "ü", "tags": ["a", "b"], "price": 1.5})
    assert r.status_code == 201 and r.json() == {"itemId": 5, "name": "ü", "tags": ["a", "b"], "price": 1.5}
    assert client.put("/json/item/9", json={"itemId": 0, "name": "x", "tags": []}).json()["itemId"] == 9
    assert client.get_json("/json/item/3?tags=a&tags=b") == {"itemId": 3, "name": "widget", "tags": ["a", "b"]}


def test_form_binds_server_side(client):
    assert client.post("/form", form=[("a", "1"), ("a", "2"), ("ü", "x y&z")]).json() == {"a": ["1", "2"], "ü": ["x y&z"]}


def test_multipart_upload(client):
    body, ctype = encode_multipart({"note": "Grüße"}, {"files": [("a.bin", det_bytes(70000, 1), "application/x-a"),
                                                                 ("b.txt", b"hello", "text/plain")]})
    d = client.post("/upload", content=body, content_type=ctype).json()
    assert d["note"] == "Grüße"
    assert [(f["name"], f["len"]) for f in d["files"]] == [("a.bin", 70000), ("b.txt", 5)]
    assert d["files"][0]["sha256"] == hashlib.sha256(det_bytes(70000, 1)).hexdigest()


@pytest.mark.parametrize("code", [200, 201, 202, 204, 206, 299, 304, 400, 401, 404, 409, 418, 429, 500, 503, 599])
@pytest.mark.parametrize("method", ["GET", "POST", "HEAD", "DELETE"])
def test_status_codes(client, code, method):
    r = client.send(method, f"/status-any/{code}", content=b"x" if method == "POST" else None)
    assert r.status_code == code and r.headers.get("x-status") == str(code)
    assert r.is_success == (200 <= code <= 299)
    if code in (204, 304) or method == "HEAD":
        assert r.content == b""


def test_large_and_duplicate_headers(client, fault):
    assert len(client.get("/cookies/set?n=3").headers.get_all("set-cookie")) == 3
    assert client.get("/headers/dup").headers.get_all("x-multi") == ["a", "b", "c, d"]
    r = client.get("/headers/big?n=60&size=500")
    assert all(r.headers.get(f"x-h{i}") == "v" * 500 for i in range(60))
    assert HttpClient(fault.url, timeout=5).get("/many-headers").headers.get("X-499") == "v"


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_followed(client, status):
    r = client.get(f"/redirect/2?status={status}")
    assert r.status_code == 200 and r.json()["path"] == "/echo/final"


def test_redirect_307_preserves_method_and_body(client):
    d = client.post("/redirect/1?status=307", content=b"keep me").json()
    assert d["method"] == "POST" and d["body_len"] == 7


def test_redirect_disabled(server):
    r = HttpClient(server, allow_auto_redirect=False).get("/redirect/1?status=302")
    assert r.status_code == 302 and r.headers.get("location") == "/echo/final"


def test_redirect_loop_stops_with_last_3xx(client):
    # .NET follows up to 50 redirects, then returns the last 3xx response instead of raising.
    t0 = time.monotonic()
    r = client.get("/redirect-loop")
    assert r.status_code == 302 and time.monotonic() - t0 < 5


# ---------------------------------------------------------------- validation
@pytest.mark.parametrize("name,value", [("Bad Name", "x"), ("X", "a\x00b"), ("X", "a\r\nInjected: 1"), ("", "x")])
def test_invalid_headers_rejected_before_sending(client, name, value):
    with pytest.raises(InvalidHeaderError):
        client.get("/echo", headers=[(name, value)])


def test_custom_method_case_preserved(client):
    assert client.send("PROPFIND", "/echo").status_code in (200, 405)
    assert client.send("get", "/echo").json()["method"] == "GET"


# ---------------------------------------------------------------- transport faults
@pytest.mark.parametrize("path", ["/truncated", "/reset", "/close-no-response", "/garbage", "/bad-chunked", "/bad-gzip"])
@pytest.mark.parametrize("api", ["sync", "async"])
def test_transport_faults(fault, path, api):
    with pytest.raises(HttpRequestError):
        _send(HttpClient(fault.url, timeout=5), api, "GET", path)


@pytest.mark.parametrize("path,body", [("/chunked-trailers", b"hello world"), ("/no-length-close", b"z" * 5000),
                                       ("/http10", b"ok"), ("/100-continue-then-200", b"ok")])
def test_valid_framings(fault, path, body):
    assert HttpClient(fault.url, timeout=5).get(path).content == body


def test_status_outside_known_range(fault):
    r = HttpClient(fault.url, timeout=5).get("/status-999")
    assert r.status_code == 999 and r.reason_phrase == "Weird"


def test_stale_keepalive(fault):
    c = HttpClient(fault.url, timeout=5)
    for _ in range(30):
        assert c.get("/close-after").content == b"ok"
        time.sleep(0.05)


@pytest.mark.parametrize("api", ["sync", "async"])
def test_large_body_truncated(fault, api):
    with pytest.raises(HttpRequestError):
        _send(HttpClient(fault.url, timeout=5), api, "GET", "/truncated-big")


@pytest.mark.parametrize("api", ["sync", "async"])
def test_large_body_timeout_and_cancel(fault, api):
    t0 = time.monotonic()
    with pytest.raises(HttpTimeoutError):
        _send(HttpClient(fault.url, timeout=0.5), api, "GET", "/stall-big")
    assert time.monotonic() - t0 < 1.5
    cts = CancellationTokenSource()
    cts.cancel_after(0.3)
    t0 = time.monotonic()
    with pytest.raises(OperationCanceledError):
        _send(HttpClient(fault.url, timeout=None), api, "GET", "/stall-big", token=cts.token)
    assert time.monotonic() - t0 < 1.5


@pytest.mark.parametrize("n", [262_143, 262_144, 3_000_001])
def test_bodies_around_the_deferred_threshold(client, n):
    for api in ("sync", "async"):
        status, data = _send(client, api, "GET", f"/bytes/{n}?seed=9")
        assert status == 200 and data == det_bytes(n, 9)
        assert type(data) is bytes


def test_readinto_and_read_sizes(client):
    with client.get("/bytes/1000000?seed=4", stream=True) as r:
        buf = bytearray(1000000)
        view, total = memoryview(buf), 0
        while got := r.readinto(view[total:total + 70_000]):
            total += got
    assert total == 1000000 and bytes(buf) == det_bytes(1000000, 4)
    with client.get("/stream/300000?seed=5&chunk=7777", stream=True) as r:
        parts = [r.read(n) for n in (1, 10, 100_000, 1 << 20)]   # read(n) returns up to n bytes
        assert all(len(p) <= n for p, n in zip(parts, (1, 10, 100_000, 1 << 20)))
        parts += list(r.iter_bytes(1 << 20))
    assert b"".join(parts) == det_bytes(300000, 5)


def test_connection_refused():
    with pytest.raises(HttpRequestError):
        HttpClient(timeout=2).get("http://127.0.0.1:1/")


# ---------------------------------------------------------------- timeouts / cancellation / pool
@pytest.mark.parametrize("api", ["sync", "async"])
@pytest.mark.parametrize("path", ["/slow/headers?delay=3", "/slow/body?chunks=30&delay=0.1"])
def test_timeout_is_whole_request_and_typed(server, api, path):
    c = HttpClient(server, timeout=0.5)
    t0 = time.monotonic()
    with pytest.raises(HttpTimeoutError):
        _send(c, api, "GET", path)
    assert time.monotonic() - t0 < 1.2


def test_stall_body_fault_times_out(fault):
    t0 = time.monotonic()
    with pytest.raises(HttpTimeoutError):
        HttpClient(fault.url, timeout=0.5).get("/stall-body")
    assert time.monotonic() - t0 < 1.5


@pytest.mark.parametrize("api", ["sync", "async"])
def test_timeout_and_cancellation_cover_pool_wait(server, api):
    c = HttpClient(server, max_connections_per_server=1, timeout=0.5)
    held = c.get("/bytes/5000000", stream=True)     # holds the only connection
    t0 = time.monotonic()
    with pytest.raises(HttpTimeoutError):
        _send(c, api, "GET", "/echo")
    assert time.monotonic() - t0 < 1.0
    c2 = HttpClient(server, max_connections_per_server=1, timeout=None)
    held2 = c2.get("/bytes/5000000", stream=True)
    cts = CancellationTokenSource()
    cts.cancel_after(0.2)
    t0 = time.monotonic()
    with pytest.raises(OperationCanceledError):
        if api == "sync":
            c2.get("/echo", token=cts.token)
        else:
            wait_result(c2.get_async("/echo", token=cts.token))
    assert time.monotonic() - t0 < 1.0
    held.close()
    held2.close()
    assert c.get("/echo/after").status_code == 200


@pytest.mark.parametrize("api", ["sync", "async"])
@pytest.mark.parametrize("phase", ["before", "headers", "body", "stream"])
def test_cancellation_phases(server, api, phase):
    c = HttpClient(server, timeout=None)
    cts = CancellationTokenSource()
    uri = {"before": "/echo", "headers": "/slow/headers?delay=5"}.get(phase, "/slow/body?chunks=50&delay=0.1")
    cts.cancel() if phase == "before" else cts.cancel_after(0.3)
    t0 = time.monotonic()
    with pytest.raises(OperationCanceledError):
        if phase == "stream":
            with c.get(uri, stream=True) as r:
                for _ in r.iter_bytes(100, token=cts.token):
                    pass
        elif api == "sync":
            c.get(uri, token=cts.token)
        else:
            wait_result(c.get_async(uri, token=cts.token))
    assert time.monotonic() - t0 < 1.5


@pytest.mark.parametrize("how", ["close", "cancel", "gc"])
def test_partially_read_streams_release_connections(server, how):
    c = HttpClient(server, max_connections_per_server=2, timeout=3)
    for _ in range(6):
        cts = CancellationTokenSource()
        r = c.get("/bytes/100000", stream=True, token=cts.token)
        r.read(10)
        if how == "cancel":
            cts.cancel()
            with pytest.raises(OperationCanceledError):
                r.read(10, token=cts.token)
        if how == "gc":
            del r
            import gc
            gc.collect()
        else:
            r.close()
    assert c.get("/echo/after").status_code == 200


def test_cancelled_connections_not_reused(server):
    c = HttpClient(server, max_connections_per_server=1, timeout=10)
    for _ in range(20):
        cts = CancellationTokenSource()
        cts.cancel_after(0.15)
        with pytest.raises(OperationCanceledError):
            c.get("/slow/body?chunks=50&delay=0.05", token=cts.token)
        assert c.get("/echo/after").json()["path"] == "/echo/after"


def test_close_client_with_requests_in_flight(server):
    c = HttpClient(server, timeout=10)
    t = c.get_async("/slow/headers?delay=0.5")
    time.sleep(0.1)
    c.close()
    try:
        wait_result(t, 5)
    except Exception:
        pass   # completing or failing are both fine; hanging is not
    with pytest.raises(RuntimeError):
        c.get("/echo")


# ---------------------------------------------------------------- hammers
def test_thread_hammer(server):
    c = HttpClient(server, max_connections_per_server=16, timeout=60)
    stop = time.monotonic() + HAMMER_SECONDS
    counts: Counter[str] = Counter()
    errors: list[str] = []
    lock = threading.Lock()
    small = [b for b in BODIES if b.size_hint <= 300_000]

    def worker(seed: int) -> None:
        rng = random.Random(seed)
        while time.monotonic() < stop:
            api = rng.choice(["sync", "async", "stream"])
            try:
                if rng.random() < 0.2:
                    n = rng.choice([0, 777, 250_000])
                    _, data = _send(c, api, "GET", f"/bytes/{n}?seed={seed}")
                    assert data == det_bytes(n, seed)
                else:
                    method, path, query, body = rng.choice(METHODS), rng.choice(PATHS), rng.choice(QUERIES), rng.choice(small)
                    header = rng.choice([h for h in HEADERS if h.name != "default+override"])  # defaults are client-wide
                    h = Headers()
                    header.apply(None, h)
                    status, raw = _send(c, api, method, path[0] + query[0], headers=h, **body.make())
                    assert status == 200
                    if method != "HEAD":
                        check_echo(decode_echo(raw), method=method, path=path[1], query=query[1], headers=header.expect, body=body)
                with lock:
                    counts[api] += 1
            except Exception as e:
                with lock:
                    errors.append(f"{type(e).__name__}: {e}"[:200])

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(64)]
    [t.start() for t in ts]
    [t.join(HAMMER_SECONDS + 120) for t in ts]
    print(f"\nthread hammer: {sum(counts.values())} requests in {HAMMER_SECONDS:.0f} s, {len(errors)} errors")
    assert not any(t.is_alive() for t in ts), "worker hung"
    assert not errors, "\n".join(errors[:20])


def test_task_hammer(server):
    c = HttpClient(server, max_connections_per_server=32, timeout=60)
    t0 = time.monotonic()
    threads0 = threading.active_count()
    for wave in range(5):
        tasks = [c.post_async(f"/echo/t?uid={wave * 1000 + i}", content=det_bytes(i * 3, i)) for i in range(1000)]
        results = wait_result(Task.when_all(tasks), 120)
        for i, r in enumerate(results):
            assert r.json()["body_sha256"] == hashlib.sha256(det_bytes(i * 3, i)).hexdigest()
    print(f"\ntask hammer: 5000 requests in {time.monotonic() - t0:.1f}s, python threads {threads0} -> {threading.active_count()}")
    assert threading.active_count() <= threads0 + 2, "async requests should not cost Python threads"


def test_hammer_with_random_cancellation(server):
    c = HttpClient(server, max_connections_per_server=8, timeout=30)
    stop = time.monotonic() + HAMMER_SECONDS
    stats: Counter[str] = Counter()
    bad: list[str] = []
    lock = threading.Lock()

    def worker(seed: int) -> None:
        rng = random.Random(seed)
        while time.monotonic() < stop:
            cancel = rng.random() < 0.3
            cts = CancellationTokenSource()
            if cancel:
                cts.cancel_after(rng.uniform(0, 0.05))
            uri = rng.choice(["/slow/body?chunks=5&delay=0.01", "/bytes/200000", "/echo/x", "/stream/100000"])
            try:
                if rng.random() < 0.5:
                    c.get(uri, token=cts.token)
                else:
                    wait_result(c.get_async(uri, token=cts.token), 30)
                k = "ok"
            except OperationCanceledError:
                k = "cancelled"
            except Exception as e:
                k = "error"
                if not cancel:
                    with lock:
                        bad.append(f"{uri} {type(e).__name__}: {e}"[:200])
            with lock:
                stats[k] += 1

    ts = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(16)]
    [t.start() for t in ts]
    [t.join(HAMMER_SECONDS + 60) for t in ts]
    print(f"\ncancellation hammer: {dict(stats)}")
    assert not any(t.is_alive() for t in ts)
    assert not bad, "\n".join(bad[:15])


def test_abandoned_client_finishes_its_async_requests(server):
    import gc
    tasks = [HttpClient(server).get_async("/slow/headers?delay=0.2") for _ in range(5)]
    gc.collect()
    assert [wait_result(t).status_code for t in tasks] == [200] * 5


def test_close_racing_with_sends_fails_cleanly(server):
    for _ in range(20):
        c = HttpClient(server, timeout=5)
        errors: list[BaseException] = []

        def spam():
            for _ in range(50):
                try:
                    c.get("/echo")
                except (RuntimeError, HttpRequestError) as e:
                    errors.append(e)
                    return
        ts = [threading.Thread(target=spam) for _ in range(4)]
        [t.start() for t in ts]
        time.sleep(0.01)
        c.close()
        [t.join(10) for t in ts]
        assert not any(t.is_alive() for t in ts)


def test_exit_with_requests_in_flight_does_not_crash(server):
    """Completions from .NET threads must not reach Python during interpreter shutdown (was a segfault)."""
    import subprocess
    import sys
    script = ("import sys\nfrom flpit.http import HttpClient\n"
              "c = HttpClient(sys.argv[1], timeout=10)\n"
              "tasks = [c.get_async('/echo') for _ in range(3000)]\n")
    for _ in range(8):
        r = subprocess.run([sys.executable, "-c", script, server], capture_output=True, timeout=60)
        assert r.returncode == 0, (r.returncode, r.stderr.decode()[-500:])
