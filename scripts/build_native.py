"""Build the NativeAOT library (native/) and copy it into src/flpit/http/_lib/.

    python scripts/build_native.py            # uses nuget.org for the NativeAOT compiler
    python scripts/build_native.py --offline  # Ubuntu's source-built SDK: local packs only
    python scripts/build_native.py --rid linux-arm64

Needs the .NET 10 SDK (with the NativeAOT compiler: dotnet-sdk-aot-10.0 on Ubuntu) and a C
toolchain (clang or gcc) for linking. NativeAOT cannot cross-compile between operating systems.
"""
from __future__ import annotations

import argparse
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NATIVE = ROOT / "native"
DEST = ROOT / "src" / "flpit" / "http" / "_lib"
LIB_NAMES = {"Linux": "flpit_http_native.so", "Darwin": "flpit_http_native.dylib", "Windows": "flpit_http_native.dll"}


def default_rid() -> str:
    """The SDK's own RID (source-built SDKs, e.g. Ubuntu's, only ship packs for their distro RID)."""
    out = subprocess.run(["dotnet", "--info"], capture_output=True, text=True, check=True).stdout
    m = re.search(r"^\s*RID:\s*(\S+)", out, re.M)
    if m:
        return m.group(1)
    arch = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}[platform.machine().lower()]
    return {"Linux": "linux", "Darwin": "osx", "Windows": "win"}[platform.system()] + "-" + arch


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rid", help="runtime identifier (default: the SDK's RID)")
    ap.add_argument("--offline", action="store_true", help="restore from the SDK's local packs only")
    ap.add_argument("--configuration", default="Release")
    args = ap.parse_args()

    if shutil.which("dotnet") is None:
        print("error: the .NET SDK (dotnet) is not on PATH", file=sys.stderr)
        return 2
    rid = args.rid or default_rid()
    out = NATIVE / "out" / rid
    cmd = ["dotnet", "publish", str(NATIVE / "flpit_http_native.csproj"), "-c", args.configuration, "-r", rid,
           "-o", str(out), "-p:NuGetAudit=false"]
    if args.offline:
        cmd += ["--configfile", str(NATIVE / "nuget.offline.config")]
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True)

    name = LIB_NAMES[platform.system()]
    built = out / name
    if not built.exists():
        print(f"error: {built} was not produced", file=sys.stderr)
        return 1
    DEST.mkdir(parents=True, exist_ok=True)
    shutil.copy2(built, DEST / name)
    print(f"built {DEST / name} ({os.path.getsize(DEST / name) / 1e6:.1f} MB, rid {rid})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
