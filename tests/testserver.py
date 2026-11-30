"""Start the flpit-http test server (server/: ASP.NET Core minimal API on Kestrel) for tests and benchmarks.

Where the server comes from, in this order:

* FLPIT_HTTP_TEST_SERVER=http://host:port  - an already running server (CI starts the container), or
* ``dotnet`` on PATH                       - server/ is published once to server/out and run locally, or
* ``docker`` on PATH                       - the image from server/Dockerfile is built and run.

No secrets and no private dependencies: anyone with the .NET SDK or Docker can run the suite.
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time
import urllib.request
from typing import Callable

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER_DIR = os.path.join(ROOT, "server")
OUT_DIR = os.path.join(SERVER_DIR, "out")
DLL = os.path.join(OUT_DIR, "flpit-http-testserver.dll")
IMAGE = "flpit-http-testserver"


class ServerUnavailable(RuntimeError):
    """Neither a running server, the .NET SDK nor Docker is available."""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait(url: str, alive: Callable[[], bool], timeout: float = 300.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            urllib.request.urlopen(url + "/echo", timeout=1).read()
            return
        except OSError:
            if not alive():
                raise RuntimeError("test server exited before it came up")
            if time.monotonic() > deadline:
                raise RuntimeError("test server did not come up")
            time.sleep(0.1)


def _publish() -> None:
    sources = [os.path.join(SERVER_DIR, f) for f in ("Program.cs", "TestServer.csproj")]
    if os.path.exists(DLL) and os.path.getmtime(DLL) >= max(os.path.getmtime(f) for f in sources):
        return
    cmd = ["dotnet", "publish", os.path.join(SERVER_DIR, "TestServer.csproj"), "-c", "Release", "-o", OUT_DIR, "--nologo"]
    if os.environ.get("FLPIT_HTTP_NUGET_CONFIG"):           # offline machines
        cmd += ["--configfile", os.environ["FLPIT_HTTP_NUGET_CONFIG"]]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL)


def start(cpus: str | None = None) -> tuple[str, Callable[[], None]]:
    """Start the server, optionally pinned to ``cpus`` (e.g. "1" or "1-3"). Returns (base URL, stop)."""
    url = os.environ.get("FLPIT_HTTP_TEST_SERVER")
    if url:
        url = url.rstrip("/")
        _wait(url, lambda: True, timeout=60)
        return url, lambda: None

    port = free_port()
    url = f"http://127.0.0.1:{port}"
    if shutil.which("dotnet"):
        _publish()
        pin = ["taskset", "-c", cpus] if cpus and shutil.which("taskset") else []
        env = dict(os.environ, DOTNET_gcServer="1")
        proc = subprocess.Popen(pin + ["dotnet", DLL, "--urls", url], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            _wait(url, lambda: proc.poll() is None)
        except BaseException:
            proc.kill()
            raise

        def stop() -> None:
            proc.terminate()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
        return url, stop

    if shutil.which("docker"):
        subprocess.run(["docker", "build", "-q", "-t", IMAGE, SERVER_DIR], check=True, stdout=subprocess.DEVNULL)
        cpu = ["--cpuset-cpus", cpus] if cpus else []
        cid = subprocess.run(["docker", "run", "-d", "--rm", "-p", f"127.0.0.1:{port}:8080", *cpu, IMAGE],
                             check=True, capture_output=True, text=True).stdout.strip()
        _wait(url, lambda: True)
        return url, lambda: subprocess.run(["docker", "stop", "-t", "2", cid], stdout=subprocess.DEVNULL)

    raise ServerUnavailable("the test server needs FLPIT_HTTP_TEST_SERVER, the .NET SDK (dotnet) or docker")
