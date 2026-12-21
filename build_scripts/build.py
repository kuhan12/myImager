"""Build a native, stand-alone WellScan distribution with Nuitka (Windows or Linux).

Nuitka translates the Python sources into C and compiles them with the system
C compiler: the shipped program contains machine code, not Python bytecode, so
it cannot be turned back into source with decompilers (unlike PyInstaller /
cx_Freeze bundles of .pyc files).

    python build_scripts/build.py            # folder distribution  dist/WellScan.dist/
    python build_scripts/build.py --onefile  # single executable     dist/WellScan(.exe)

Prerequisites (inside the virtual env used for development):
    pip install -r requirements.txt nuitka ordered-set zstandard
    Windows: Visual Studio Build Tools (C++), or let Nuitka download MinGW
    Linux:   gcc, patchelf  (apt install gcc patchelf  or  pip install patchelf)
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import platform
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def pkg_dir(name: str) -> Path:
    spec = importlib.util.find_spec(name)
    if spec is None or not spec.submodule_search_locations:
        sys.exit(f"Package {name} is not installed in this interpreter")
    return Path(list(spec.submodule_search_locations)[0])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--onefile", action="store_true", help="single self-extracting executable")
    ap.add_argument("--jobs", type=int, default=os.cpu_count() or 2)
    a = ap.parse_args()

    win = platform.system() == "Windows"
    pkg_dir("zaber_motion")
    pkg_dir("pypylon")

    cmd = [sys.executable, "-m", "nuitka", str(ROOT / "run_wellscan.py"),
           "--standalone",
           "--assume-yes-for-downloads",
           f"--jobs={a.jobs}",
           "--enable-plugin=pyside6",
           "--include-package=wellscan",
           "--include-package=zaber_motion",
           # keep the bundle small: modules WellScan never uses
           "--nofollow-import-to=tkinter,matplotlib,IPython,pytest,setuptools,scipy,pandas",
           "--noinclude-qt-translations",
           f"--output-dir={ROOT / 'dist'}",
           "--output-filename=WellScan",
           "--product-name=WellScan",
           "--file-version=1.1.0.0",
           "--product-version=1.1.0.0",
           "--company-name=WellScan",
           "--file-description=Well-plate imaging",
           ]
    # Nuitka's package configuration already bundles the native parts of both SDKs:
    #   zaber_motion_bindings/zaber-motion-core-*  and the pylon runtime + transport layers in pypylon/.
    # pylon's optional "data processing" (vTools / AI) add-on is not used and is large -> excluded.
    cmd += ["--nofollow-import-to=pypylon.pylondataprocessing",
            "--noinclude-data-files=pypylon/pylondataprocessingplugins/**",
            "--noinclude-data-files=pypylon/dataprocessingpluginsb/**",
            "--noinclude-dlls=pypylon/pylondataprocessingplugins/**",
            "--noinclude-dlls=pypylon/dataprocessingpluginsb/**",
            "--noinclude-dlls=pypylon/*PylonDataProcessing*"]
    if win:
        cmd += ["--windows-console-mode=attach"]     # GUI app; console output only when started from a shell
        icon = ROOT / "build_scripts" / "wellscan.ico"
        if icon.exists():
            cmd.append(f"--windows-icon-from-ico={icon}")
    if a.onefile:
        cmd.append("--onefile")

    print(" ".join(cmd))
    r = subprocess.call(cmd, cwd=ROOT)
    if r == 0:
        out = ROOT / "dist" / ("WellScan" + (".exe" if win else "") if a.onefile else "run_wellscan.dist")
        print(f"\nBuild OK -> {out}")
    sys.exit(r)


if __name__ == "__main__":
    main()
