"""flpit.http quickstart: sync calls, flpit Tasks, cancellation, streaming.

    uv run python examples/quickstart.py https://httpbin.org
"""
import sys

from flpit.http import HttpClient, HttpStatusError, HttpTimeoutError
from flpit.task import CancellationTokenSource, OperationCanceledError, Task

base = sys.argv[1] if len(sys.argv) > 1 else "https://httpbin.org"

with HttpClient(base, timeout=10, default_request_headers={"User-Agent": "flpit-http-example"}) as client:
    # Sync: blocks this thread (GIL released), safe to share the client across threads.
    r = client.get("/get", headers={"X-Demo": "1"})
    print(r.status_code, r.version, r.headers.get("content-type"))

    # Bodies: json=, form=, text=, content= (bytes or a file object), content_type=.
    print(client.post("/post", json={"name": "widget", "tags": ["a", "b"]}).json()["json"])

    # Helpers raise HttpStatusError for non-2xx.
    try:
        client.get_json("/status/404")
    except HttpStatusError as e:
        print("status error:", e.status_code)

    # Async: flpit Tasks completed from .NET's thread pool; no Python thread waits.
    async def fan_out():
        tasks = [client.get_json_async(f"/anything/{i}") for i in range(10)]
        results = await Task.when_all(tasks)
        return [res["url"] for res in results]
    print(Task.run(fan_out).result()[:2], "...")

    # Cancellation: a flpit token cancels the request in any phase.
    cts = CancellationTokenSource()
    cts.cancel_after(0.5)
    try:
        client.get("/delay/5", token=cts.token)
    except OperationCanceledError:
        print("cancelled after 0.5 s")

    # Timeouts cover the whole request (the body too, unless stream=True).
    try:
        HttpClient(base, timeout=0.5).get("/delay/3")
    except HttpTimeoutError:
        print("timed out")

    # Streaming: read in chunks, close (or `with`) to release the connection.
    with client.get("/stream-bytes/100000", stream=True) as r:
        total = sum(len(chunk) for chunk in r.iter_bytes(16384))
    print("streamed", total, "bytes")
