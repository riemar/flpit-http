"""Request building blocks for the matrix, random and hammer tests."""
from __future__ import annotations

import base64
import hashlib
import io
import json
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import parse_qsl

from payloads import rand_bytes

# (client path, path the server sees after decoding)
PATHS = [
    ("/echo", "/echo"),
    ("/echo/a/b/c", "/echo/a/b/c"),
    ("/echo/with%20space", "/echo/with space"),
    ("/echo/%E2%9C%93check", "/echo/✓check"),
    ("/echo/semi;colon,comma", "/echo/semi;colon,comma"),
    ("/echo/ü-raw", "/echo/ü-raw"),
    ("/echo/" + "seg/" * 40 + "end", "/echo/" + "seg/" * 40 + "end"),
    ("/echo/tilde~dash-under_dot.", "/echo/tilde~dash-under_dot."),
    ("/echo/at@colon:excl!", "/echo/at@colon:excl!"),
]

# (client query, expected parse_qsl pairs)
QUERIES: list[tuple[str, list[tuple[str, str]]]] = [
    ("", []),
    ("?a=1", [("a", "1")]),
    ("?a=1&a=2&b=", [("a", "1"), ("a", "2"), ("b", "")]),
    ("?q=hello%20world&plus=a+b", [("q", "hello world"), ("plus", "a b")]),
    ("?enc=%26%3D%3F%23%25", [("enc", "&=?#%")]),
    ("?u=%C3%BC%E4%B8%96", [("u", "ü世")]),
    ("?raw=ü世", [("raw", "ü世")]),
    ("?long=" + "x" * 6000, [("long", "x" * 6000)]),
    ("?arr[]=1&arr[]=2&map[k]=v", [("arr[]", "1"), ("arr[]", "2"), ("map[k]", "v")]),
    ("?flag&x=1", [("flag", ""), ("x", "1")]),
    ("?empty=&=novalue", [("empty", ""), ("", "novalue")]),
]


@dataclass
class HeaderCase:
    name: str
    apply: Callable[[Any, Any], None]        # (client.default_request_headers, request Headers)
    expect: dict[str, str]                    # lowercase name -> expected (comma-joined) value


def _set(**kv: str) -> Callable[[Any, Any], None]:
    def apply(_d: Any, h: Any) -> None:
        for k, v in kv.items():
            h[k.replace("_", "-")] = v
    return apply


HEADERS = [
    HeaderCase("none", lambda d, h: None, {}),
    HeaderCase("single", _set(X_Test="v1"), {"x-test": "v1"}),
    HeaderCase("case-mixed", lambda d, h: h.__setitem__("X-CaSe-HeAdEr", "Val"), {"x-case-header": "Val"}),
    HeaderCase("multi-add", lambda d, h: (h.add("X-Multi", "a"), h.add("X-Multi", "b")), {"x-multi": "a, b"}),
    HeaderCase("default+override",
               lambda d, h: (d.__setitem__("X-Default", "d"), d.__setitem__("X-Over", "default"),
                             h.__setitem__("X-Over", "request")),
               {"x-default": "d", "x-over": "request"}),
    # .NET parses Accept and re-serialises it as "type; q=0.9"; compared modulo that space.
    HeaderCase("auth+accept", _set(Authorization="Bearer abc.def-ghi_jkl==",
                                   Accept="application/json;q=0.9, text/plain;q=0.1"),
               {"authorization": "Bearer abc.def-ghi_jkl==", "accept": "application/json;q=0.9, text/plain;q=0.1"}),
    HeaderCase("punct", _set(X_Punct='a,b;c="d e";f=\'g\' (h) <i> [j] {k} /?=@\\'),
               {"x-punct": 'a,b;c="d e";f=\'g\' (h) <i> [j] {k} /?=@\\'}),
    HeaderCase("many", lambda d, h: [h.__setitem__(f"X-N{i}", f"v{i}") for i in range(80)],
               {f"x-n{i}": f"v{i}" for i in range(80)}),
    HeaderCase("long-value", _set(X_Long="L" * 8000), {"x-long": "L" * 8000}),
    HeaderCase("cookie", _set(Cookie="a=1; b=2; c=three"), {"cookie": "a=1; b=2; c=three"}),
]


@dataclass
class BodyCase:
    name: str
    make: Callable[[], dict[str, Any]]                # keyword arguments for HttpClient.send
    check: Callable[[bytes, dict[str, str]], None]    # (body the server received, its headers)
    size_hint: int = 0
    expected: bytes | None = None


def _exact(data: bytes, content_type: str | None = None):
    def check(body: bytes, headers: dict[str, str]) -> None:
        assert len(body) == len(data), (len(body), len(data))
        assert hashlib.sha256(body).digest() == hashlib.sha256(data).digest()
        if content_type is not None:
            assert headers.get("content-type") == content_type, headers.get("content-type")
    return check


def _none(body: bytes, headers: dict[str, str]) -> None:
    assert body == b""


def _json_check(body: bytes, headers: dict[str, str]) -> None:
    assert json.loads(body) == JSON_VALUE, body[:200]
    assert headers.get("content-type", "").startswith("application/json"), headers.get("content-type")


def _form_check(body: bytes, headers: dict[str, str]) -> None:
    assert parse_qsl(body.decode(), keep_blank_values=True) == FORM_PAIRS, body
    assert headers.get("content-type") == "application/x-www-form-urlencoded"


JSON_VALUE = {"name": "Grüße ✓ 世界", "n": [1, 2.5, -3, 10**18], "nested": {"t": True, "f": False, "z": None},
              "esc": "quote\" back\\ nl\n tab\t", "emoji": "🦅", "empty": {}, "list": []}
FORM_PAIRS = [("a", "1"), ("a", "2"), ("sp ace", "x y"), ("amp&", "=eq?"), ("ü", "世界"), ("empty", "")]


def _bodies() -> list[BodyCase]:
    out = [
        BodyCase("none", lambda: {}, _none),
        BodyCase("empty-bytes", lambda: {"content": b""}, _exact(b""), 0, b""),
        BodyCase("text-utf8", lambda: {"text": "Grüße ✓ 世界 🦅"},
                 _exact("Grüße ✓ 世界 🦅".encode(), "text/plain; charset=utf-8"), 0, "Grüße ✓ 世界 🦅".encode()),
        BodyCase("bytes-latin1-csv", lambda: {"content": "Grüße".encode("latin-1"), "content_type": "text/csv; charset=latin-1"},
                 _exact("Grüße".encode("latin-1"), "text/csv; charset=latin-1"), 0, "Grüße".encode("latin-1")),
        BodyCase("json", lambda: {"json": JSON_VALUE}, _json_check),
        BodyCase("form", lambda: {"form": FORM_PAIRS}, _form_check),
        BodyCase("file-300k", lambda: {"content": io.BytesIO(rand_bytes(300_000, 7)), "content_type": "application/x-bin"},
                 _exact(rand_bytes(300_000, 7), "application/x-bin"), 300_000, rand_bytes(300_000, 7)),
    ]
    for n in (1, 1023, 65_537, 1_048_576, 5_000_000):
        out.append(BodyCase(f"bytes-{n}", (lambda n=n: {"content": rand_bytes(n, n), "content_type": "application/octet-stream"}),
                            _exact(rand_bytes(n, n), "application/octet-stream"), n, rand_bytes(n, n)))
    return out


BODIES = _bodies()
METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"]


def decode_echo(raw: bytes) -> dict[str, Any]:
    d = json.loads(raw)
    joined: dict[str, list[str]] = {}
    for k, v in d["headers"]:
        joined.setdefault(k.lower(), []).append(v)
    d["hdr"] = {k: ", ".join(v).replace("; q=", ";q=") for k, v in joined.items()}
    return d


def check_echo(echo: dict[str, Any], *, method: str, path: str, query: list[tuple[str, str]],
               headers: dict[str, str], body: BodyCase) -> None:
    assert echo["method"] == method
    assert echo["path"] == path, (echo["path"], path)
    assert parse_qsl(echo["query_string"], keep_blank_values=True) == query, (echo["query_string"], query)
    for k, v in headers.items():
        assert echo["hdr"].get(k) == v, (k, echo["hdr"].get(k), v)
    if body.expected is not None:
        assert echo["body_len"] == len(body.expected), (echo["body_len"], len(body.expected))
        assert echo["body_sha256"] == hashlib.sha256(body.expected).hexdigest()
    if echo["body_b64"] is not None:
        body.check(base64.b64decode(echo["body_b64"]), echo["hdr"])
    elif body.expected is None:
        raise AssertionError("no reference bytes for a large body")
