"""Wheel build hook: ship the NativeAOT library and tag the wheel for this platform.

If src/flpit/http/_lib has no library yet (e.g. building from the sdist) and the .NET SDK is
available, it is built first with scripts/build_native.py; extra arguments for it can be passed
in FLPIT_HTTP_NATIVE_BUILD_ARGS (e.g. "--offline"). The wheel is tagged py3-none-<platform>: the library has a C ABI
and does not link against libpython.
"""
from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

NAMES = {"Linux": "flpit_http_native.so", "Darwin": "flpit_http_native.dylib", "Windows": "flpit_http_native.dll"}


class CustomBuildHook(BuildHookInterface):
    def initialize(self, version: str, build_data: dict) -> None:
        if self.target_name != "wheel":
            return
        root = Path(self.root)
        lib = root / "src" / "flpit" / "http" / "_lib" / NAMES[platform.system()]
        if not lib.exists():
            if shutil.which("dotnet") is None:
                raise RuntimeError(f"{lib} is missing and the .NET SDK is not installed to build it")
            extra = os.environ.get("FLPIT_HTTP_NATIVE_BUILD_ARGS", "").split()
            subprocess.run([sys.executable, str(root / "scripts" / "build_native.py"), *extra], check=True)
        build_data["pure_python"] = False
        build_data["tag"] = "py3-none-" + sysconfig.get_platform().replace("-", "_").replace(".", "_")
