"""Deterministic payloads; server/Program.cs (Payload.Det) produces the same bytes."""
import functools
import hashlib
import random


@functools.lru_cache(maxsize=64)
def det_bytes(n: int, seed: int = 0) -> bytes:
    out = bytearray()
    block = hashlib.sha256(f"{seed}".encode()).digest()
    while len(out) < n:
        out += block
        block = hashlib.sha256(block).digest()
    return bytes(out[:n])


def rand_bytes(n: int, seed: int) -> bytes:
    return random.Random(seed).randbytes(n)


def encode_multipart(fields: dict[str, str], files: dict[str, list[tuple[str, bytes, str]]]) -> tuple[bytes, str]:
    boundary = "flpit-http-" + hashlib.sha1(repr((sorted(fields), sorted(files))).encode()).hexdigest()[:16]
    out = bytearray()
    for name, value in fields.items():
        out += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n".encode() + value.encode() + b"\r\n"
    for name, entries in files.items():
        for filename, data, ctype in entries:
            out += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; filename=\"{filename}\"\r\n"
                    f"Content-Type: {ctype}\r\n\r\n").encode() + data + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"
