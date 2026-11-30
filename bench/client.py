"""One benchmark cell: a client library x a scenario, run in a fresh process (see run.py).

Prints a JSON line: per-trial wall time, latencies, and client-process CPU seconds.
"""
from __future__ import annotations

import asyncio
import json
import os
import resource
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

BASE = sys.argv[1]
CLIENT = sys.argv[2]
SCENARIO = sys.argv[3]
CONC = int(sys.argv[4])
N = int(sys.argv[5])
TRIALS = int(sys.argv[6])

UPLOAD = os.urandom(1 << 20)
JSON_BODY = {"name": "widget", "tags": ["a", "b", "c"], "n": list(range(50)), "s": "x" * 500}

SCEN = {
    # name: (method, path, body kind, expected response length or None)
    "get_small": ("GET", "/bytes/128", None, 128),
    "get_1mb": ("GET", "/bytes/1048576", None, 1048576),
    "post_json": ("POST", "/json/echo", "json", None),
    "post_1mb": ("POST", "/sink", "upload", None),
    "get_query_headers": ("GET", "/bytes/128?a=1&b=two&c=%C3%BC&d=" + "x" * 200, "headers", 128),
}
METHOD, PATH, BODY, EXPECT = SCEN[SCENARIO]
URL = BASE + PATH
HDRS = {f"X-H{i}": f"value-{i}" for i in range(10)} | {"Authorization": "Bearer " + "t" * 200}


def cpu() -> float:
    r = resource.getrusage(resource.RUSAGE_SELF)
    return r.ru_utime + r.ru_stime


# ------------------------------------------------------------------ sync clients
def make_sync():
    if CLIENT == "flpit_http":
        from flpit.http import HttpClient
        c = HttpClient(max_connections_per_server=max(CONC, 10), timeout=60)

        def one():
            r = c.send(METHOD, URL, json=JSON_BODY if BODY == "json" else None,
                       content=UPLOAD if BODY == "upload" else None, headers=HDRS if BODY == "headers" else None)
            assert r.status_code == 200
            return len(r.content)
        return one, c.close
    if CLIENT == "httpx":
        import httpx
        c = httpx.Client(limits=httpx.Limits(max_connections=max(CONC, 10), max_keepalive_connections=max(CONC, 10)),
                         timeout=60)

        def one():
            r = c.request(METHOD, URL, json=JSON_BODY if BODY == "json" else None,
                          content=UPLOAD if BODY == "upload" else None, headers=HDRS if BODY == "headers" else None)
            assert r.status_code == 200
            return len(r.content)
        return one, c.close
    if CLIENT == "urllib3":
        import urllib3
        c = urllib3.PoolManager(maxsize=max(CONC, 10), block=True)

        def one():
            r = c.request(METHOD, URL, json=JSON_BODY if BODY == "json" else None,
                          body=UPLOAD if BODY == "upload" else None, headers=HDRS if BODY == "headers" else None,
                          retries=False)
            assert r.status == 200
            return len(r.data)
        return one, c.clear
    if CLIENT == "requests":
        import requests
        from requests.adapters import HTTPAdapter
        s = requests.Session()
        s.mount("http://", HTTPAdapter(pool_connections=4, pool_maxsize=max(CONC, 10)))

        def one():
            r = s.request(METHOD, URL, json=JSON_BODY if BODY == "json" else None,
                          data=UPLOAD if BODY == "upload" else None, headers=HDRS if BODY == "headers" else None)
            assert r.status_code == 200
            return len(r.content)
        return one, s.close
    raise SystemExit(f"unknown client {CLIENT}")


def run_sync():
    one, close = make_sync()
    for _ in range(min(200, N)):
        one()
    trials = []
    for _ in range(TRIALS):
        lat: list[float] = []
        lk = threading.Lock()

        def timed(_):
            t = time.perf_counter()
            one()
            d = time.perf_counter() - t
            with lk:
                lat.append(d)
        c0, t0 = cpu(), time.perf_counter()
        if CONC == 1:
            for i in range(N):
                timed(i)
        else:
            with ThreadPoolExecutor(CONC) as ex:
                list(ex.map(timed, range(N)))
        trials.append({"wall": time.perf_counter() - t0, "cpu": cpu() - c0, "lat": lat})
    close()
    return trials


# ------------------------------------------------------------------ flpit Tasks
SAMPLE = 100


def run_flpit_http_async():
    from flpit.http import HttpClient
    from flpit.task import Task
    # The connection pool does the limiting: at most CONC requests are in flight, the rest wait in
    # .NET's pool for a free connection. That matches the asyncio clients below, which gate CONC
    # requests with a semaphore. No semaphore, Task.run or coroutine per request here: each
    # send_async already is the Task, and a user would write it this way.
    c = HttpClient(max_connections_per_server=CONC, timeout=60)
    kw = dict(json=JSON_BODY if BODY == "json" else None, content=UPLOAD if BODY == "upload" else None,
              headers=HDRS if BODY == "headers" else None)

    def stamp(task, state):
        start, lat = state
        response = task.result()
        lat.append(time.perf_counter() - start)
        return response

    def trial(n, lat):
        # Latency is sampled: only every SAMPLE-th request gets a timing continuation. Timing every
        # request would put a wrapper around each one again and skew the throughput this measures.
        # All n requests are queued at once, so a sample's latency includes its wait in the pool
        # queue; the mean time on the wire follows from Little's law (mean_ms_little). Later the
        # timing could come from .NET with the response itself (start and end stamped natively).
        tasks = []
        for i in range(n):
            if i % SAMPLE:
                tasks.append(c.send_async(METHOD, URL, **kw))
            else:
                start = time.perf_counter()
                tasks.append(c.send_async(METHOD, URL, **kw).continue_with(stamp, (start, lat)))
        responses = Task.when_all(tasks).result()
        assert all(r.status_code == 200 for r in responses)

    trial(min(200, N), [])
    trials = []
    for _ in range(TRIALS):
        lat: list[float] = []
        c0, t0 = cpu(), time.perf_counter()
        trial(N, lat)
        trials.append({"wall": time.perf_counter() - t0, "cpu": cpu() - c0, "lat": lat, "lat_includes_queue": True})
    c.close()
    return trials


def run_asyncio(kind):
    async def main():
        if kind == "httpx_async":
            import httpx
            c = httpx.AsyncClient(limits=httpx.Limits(max_connections=max(CONC, 10),
                                                      max_keepalive_connections=max(CONC, 10)), timeout=60)

            async def req():
                r = await c.request(METHOD, URL, json=JSON_BODY if BODY == "json" else None,
                                    content=UPLOAD if BODY == "upload" else None,
                                    headers=HDRS if BODY == "headers" else None)
                assert r.status_code == 200
            close = c.aclose
        else:
            import aiohttp
            c = aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=max(CONC, 10)))

            async def req():
                async with c.request(METHOD, URL, json=JSON_BODY if BODY == "json" else None,
                                     data=UPLOAD if BODY == "upload" else None,
                                     headers=HDRS if BODY == "headers" else None) as r:
                    await r.read()
                    assert r.status == 200
            close = c.close

        async def trial(lat, n):
            sem = asyncio.Semaphore(CONC)

            async def one():
                async with sem:
                    t = time.perf_counter()
                    await req()
                    lat.append(time.perf_counter() - t)
            await asyncio.gather(*(one() for _ in range(n)))
        await trial([], min(200, N))
        trials = []
        for _ in range(TRIALS):
            lat: list[float] = []
            c0, t0 = cpu(), time.perf_counter()
            await trial(lat, N)
            trials.append({"wall": time.perf_counter() - t0, "cpu": cpu() - c0, "lat": lat})
        await close()
        return trials
    return asyncio.run(main())


if CLIENT == "flpit_http_async":
    trials = run_flpit_http_async()
elif CLIENT in ("httpx_async", "aiohttp"):
    trials = run_asyncio(CLIENT)
else:
    trials = run_sync()


def pct(v, p):
    v = sorted(v)
    return v[min(len(v) - 1, int(p * len(v)))]


walls = [t["wall"] for t in trials]
best = sorted(trials, key=lambda t: t["wall"])[len(trials) // 2]  # median trial
lat = [x for t in trials for x in t["lat"]]
print(json.dumps({
    "client": CLIENT, "scenario": SCENARIO, "conc": CONC, "n": N, "trials": TRIALS,
    "rps_median": N / statistics.median(walls), "rps_min": N / max(walls), "rps_max": N / min(walls),
    "cpu_us_per_req": statistics.median(t["cpu"] for t in trials) / N * 1e6,
    "p50_ms": pct(lat, 0.5) * 1e3 if lat else None, "p99_ms": pct(lat, 0.99) * 1e3 if lat else None,
    "mean_ms_little": CONC / (N / statistics.median(walls)) * 1e3,  # Little's law: in flight / throughput
    "lat_includes_queue": bool(trials[0].get("lat_includes_queue")),
    "threads_end": threading.active_count(),
}))
