"""fork() after the .NET runtime has run: the child gets a fresh runtime instead of hanging."""
from __future__ import annotations

import json
import os
import sys
import time
import warnings

import pytest

from flpit.http import ForkedProcessError, HttpClient

pytestmark = pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork()")


def _in_child(fn, timeout: float = 15.0):
    """Run fn() in a forked child; return its JSON-able result (or raise if it hung/crashed)."""
    r, w = os.pipe()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)   # fork with threads running
        pid = os.fork()
    if pid == 0:
        os.close(r)
        try:
            out = {"ok": fn()}
        except BaseException as e:  # noqa: BLE001
            out = {"error": f"{type(e).__name__}: {e}"}
        os.write(w, json.dumps(out).encode())
        os._exit(0)
    os.close(w)
    deadline = time.monotonic() + timeout
    while True:
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            break
        if time.monotonic() > deadline:
            os.kill(pid, 9)
            os.waitpid(pid, 0)
            raise AssertionError("forked child hung")
        time.sleep(0.02)
    data = os.read(r, 1 << 16)
    os.close(r)
    assert os.waitstatus_to_exitcode(status) == 0, status
    return json.loads(data)


def test_fork_after_use_gives_child_a_fresh_runtime(server):
    parent = HttpClient(server)
    assert parent.get("/echo").status_code == 200
    assert parent.get_async("/echo").result().status_code == 200       # .NET thread pool has run

    def child():
        c = HttpClient(server, timeout=5)
        sync = c.get("/echo/child").json()["path"]
        async_ = c.get_json_async("/echo/child-async").result()["path"]
        return [sync, async_]
    assert _in_child(child) == {"ok": ["/echo/child", "/echo/child-async"]}
    assert parent.get("/echo/parent-still-fine").status_code == 200


def test_client_from_before_fork_raises_in_child(server):
    parent = HttpClient(server)
    parent.get("/echo")
    out = _in_child(lambda: parent.get("/echo").status_code)
    assert out["error"].startswith("ForkedProcessError")
    assert issubclass(ForkedProcessError, RuntimeError)


def test_fork_before_any_use(server):
    code = ("import os, json, sys\nimport flpit.http as h\n"
            "pid = os.fork()\n"
            "if pid == 0:\n"
            "    print(json.dumps(h.HttpClient(sys.argv[1]).get('/echo').status_code), flush=True); os._exit(0)\n"
            "os.waitpid(pid, 0)\n")
    import subprocess
    r = subprocess.run([sys.executable, "-W", "ignore", "-c", code, server], capture_output=True, text=True, timeout=30)
    assert r.stdout.strip() == "200", r.stderr[-500:]


def test_grandchild_fork(server):
    HttpClient(server).get("/echo")

    def child():
        HttpClient(server).get("/echo")
        return _in_child(lambda: HttpClient(server, timeout=5).get("/echo/grandchild").json()["path"])
    assert _in_child(child, timeout=30) == {"ok": {"ok": "/echo/grandchild"}}
