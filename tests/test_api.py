"""API surface that needs no echo server: headers, request building, loading, errors."""
from __future__ import annotations

import pytest

import flpit.http as fh
from flpit.http import Headers, HttpClient, HttpStatusError
from flpit.http import _native as N


def test_headers_semantics():
    h = Headers({"A": "1"})
    h.add("a", "2")
    assert h.get_all("A") == ["1", "2"] and h["a"] == "1, 2" and "A" in h and len(h) == 2
    h["A"] = "3"
    assert h.items() == [("A", "3")]
    del h["a"]
    assert "a" not in h and h.get("a") is None
    with pytest.raises(KeyError):
        h["missing"]
    h2 = Headers([("X", "1"), ("x", "2"), ("Y", "3")])
    assert list(h2) == ["X", "Y"]


def test_abi_and_library_loaded():
    assert N.lib().fh_abi_version() == N.ABI_VERSION
    assert fh.__version__


def test_header_block_encoding_roundtrip_lengths():
    blob = N.encode_headers([("A", "ü"), ("Empty", "")])
    assert blob[:4] == (1).to_bytes(4, "little") and b"A" in blob and "ü".encode() in blob


def test_closed_client_raises():
    c = HttpClient()
    c.close()
    with pytest.raises(RuntimeError):
        c.get("http://127.0.0.1:1/")


def test_status_error_carries_code():
    e = HttpStatusError(404, "Not Found", "http://x/")
    assert e.status_code == 404 and "404" in str(e)


def test_free_threading_not_disabled_by_import():
    import sys
    if hasattr(sys, "_is_gil_enabled") and sysconfig_free_threaded():
        assert not sys._is_gil_enabled(), "importing flpit.http re-enabled the GIL"


def sysconfig_free_threaded() -> bool:
    import sysconfig
    return bool(sysconfig.get_config_var("Py_GIL_DISABLED"))
