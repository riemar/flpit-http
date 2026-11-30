"""Fixtures: the flpit-http test server (server/, ASP.NET Core on Kestrel) and a raw fault server.

The test server runs in its own process or container; see tests/testserver.py for where it comes from.
"""
from __future__ import annotations

import os
import sys
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from fault_server import FaultServer  # noqa: E402
import testserver  # noqa: E402


@pytest.fixture(scope="session")
def server():
    try:
        url, stop = testserver.start()
    except testserver.ServerUnavailable as e:
        pytest.skip(str(e))
    yield url
    stop()


@pytest.fixture()
def fault():
    f = FaultServer()
    yield f
    f.close()


def wait_result(task, timeout: float = 30.0):
    """Poll a flpit Task with a deadline so a hang fails the test instead of freezing it."""
    end = time.monotonic() + timeout
    while not task.done():
        if time.monotonic() > end:
            raise TimeoutError("task did not complete in time")
        time.sleep(0.001)
    return task.result()
