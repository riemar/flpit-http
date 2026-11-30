"""Benchmark flpit.http against urllib3, httpx, requests and aiohttp.

    uv run --group bench python bench/run.py                 # all clients, default plan
    uv run --group bench python bench/run.py flpit_http,aiohttp
    TRIALS=3 PLAN=get_small:1:2000,get_small:64:4000 uv run --group bench python bench/run.py

The test server (server/, ASP.NET Core on Kestrel; see tests/testserver.py) and the clients get separate
CPUs: half and half with 4+ CPUs (8 CPUs: clients on 0-3, server on 4-7), client on CPU 0 and server on the
rest with 2-3 CPUs. CLIENT_CPUS and SERVER_CPUS override (e.g. CLIENT_CPUS=0-3 SERVER_CPUS=4-7). Each client
cell runs in a fresh process, so client CPU per request is measured on its own. Results: bench/results.json.
"""
import itertools
import json
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
TESTS = os.path.join(HERE, "..", "tests")
sys.path.insert(0, TESTS)
import testserver  # noqa: E402
PY = sys.executable
CLIENTS = ["flpit_http", "urllib3", "httpx", "requests", "flpit_http_async", "httpx_async", "aiohttp"]
PLAN = [("get_small", 1, 2000), ("get_query_headers", 1, 2000), ("post_json", 1, 2000), ("get_1mb", 1, 200),
        ("post_1mb", 1, 200), ("get_small", 16, 4000), ("get_small", 64, 4000), ("get_small", 256, 4000)]


def cpu_split() -> tuple[str | None, str | None]:
    """CPU sets for (client, server): CLIENT_CPUS / SERVER_CPUS, else half and half (8 CPUs: 0-3 and 4-7),
    else client on 0 and server on the rest (2-3 CPUs), else no pinning."""
    n = os.cpu_count() or 1
    if shutil.which("taskset") is None or n < 2:
        return os.environ.get("CLIENT_CPUS"), os.environ.get("SERVER_CPUS")
    half = n // 2 if n >= 4 else 1
    default_client = "0" if half == 1 else f"0-{half - 1}"
    default_server = str(half) if half == n - 1 else f"{half}-{n - 1}"
    return os.environ.get("CLIENT_CPUS", default_client), os.environ.get("SERVER_CPUS", default_server)


def main():
    clients = sys.argv[1].split(",") if len(sys.argv) > 1 else CLIENTS
    plan = PLAN
    if os.environ.get("PLAN"):
        plan = [(a, int(b), int(c)) for a, b, c in (x.split(":") for x in os.environ["PLAN"].split(","))]
    trials = os.environ.get("TRIALS", "5")
    client_cpus, server_cpus = cpu_split()
    print(f"client CPUs: {client_cpus or 'any'}, server CPUs: {server_cpus or 'any'}", flush=True)
    base, stop_server = testserver.start(server_cpus)
    out = []
    try:
        for (scen, conc, n), client in itertools.product(plan, clients):
            c = (["taskset", "-c", client_cpus] if client_cpus else []) + [PY, os.path.join(HERE, "client.py"), base, client, scen,
                                                         str(conc), str(n), trials]
            res = subprocess.run(c, capture_output=True, text=True, timeout=900)
            lines = [x for x in res.stdout.splitlines() if x.startswith("{")]
            r = json.loads(lines[-1]) if lines else {"client": client, "scenario": scen, "conc": conc, "error": res.stderr[-300:]}
            out.append(r)
            if "error" in r:
                print(f"{scen:18} c={conc:<4} {client:17} ERROR {r['error'][-160:]}", flush=True)
            else:
                print(f"{scen:18} c={conc:<4} {client:17} {r['rps_median']:8.0f} req/s [{r['rps_min']:.0f}-{r['rps_max']:.0f}]  "
                      + f"p50 {r['p50_ms']:7.2f} ms  p99 {r['p99_ms']:7.2f} ms{'*' if r.get('lat_includes_queue') else ' '} "
                      + f"mean {r['mean_ms_little']:6.2f} ms  "
                      + f"cpu {r['cpu_us_per_req']:6.0f} us/req", flush=True)
    finally:
        stop_server()
    json.dump(out, open(os.path.join(HERE, "results.json"), "w"), indent=1)
    if any(r.get("lat_includes_queue") for r in out):
        print("* sampled (1 in 100), includes the wait in the connection pool's queue; mean is in flight / throughput")


if __name__ == "__main__":
    main()
