"""Startup self-test: `python run_wellscan.py selftest`

Loads every component the GUI needs one at a time and prints each step BEFORE
running it (flushed), so a silent native crash (common on Windows when a DLL
conflicts) is pinpointed by the last line printed.
"""
from __future__ import annotations

import faulthandler
import os
import platform
import sys
import time


def _step(msg: str):
    print(f"  ... {msg}", flush=True)       # printed BEFORE the step: last line = where a crash happened


def _ok(extra: str = ""):
    print(f"        OK{(' - ' + extra) if extra else ''}", flush=True)


def run(show_window_s: float = 3.0) -> int:
    faulthandler.enable()
    print("WellScan self-test", flush=True)
    print(f"  Python    {sys.version.split()[0]} ({platform.architecture()[0]}) at {sys.executable}", flush=True)
    print(f"  Platform  {platform.platform()}", flush=True)
    from .pylondiag import is_store_python
    if is_store_python():
        print("  WARNING: this is the Microsoft Store Python / app alias - install Python from python.org",
              flush=True)
    if sys.prefix == sys.base_prefix:
        print("  WARNING: no virtual environment active (run .venv\\Scripts\\activate first)", flush=True)
    failed = []

    def check(name, fn):
        _step(name)
        try:
            r = fn()
            _ok(r or "")
        except Exception as e:
            print(f"        FAILED: {type(e).__name__}: {e}", flush=True)
            failed.append(name)

    def numpy_():
        import numpy
        return numpy.__version__

    def cv2_():
        import cv2
        return cv2.__version__

    def tiff_():
        import tifffile
        return tifffile.__version__

    def qt_():
        import PySide6
        from PySide6 import QtCore, QtGui, QtWidgets  # noqa: F401
        return f"PySide6 {PySide6.__version__}, Qt {QtCore.qVersion()}"

    def zaber_():
        import zaber_motion
        from zaber_motion.ascii import Connection  # noqa: F401  (loads the native core library)
        from zaber_motion import Library
        Library.check_version()
        return getattr(zaber_motion, "__version__", "loaded")

    def pylon_():
        from pypylon import pylon
        tl = pylon.TlFactory.GetInstance().CreateTl("BaslerUsb")
        if tl is None:
            raise RuntimeError("pylon USB transport layer not available")
        devs = tl.EnumerateDevices()
        names = ", ".join(d.GetModelName() for d in devs) or "no camera connected"
        ver = getattr(pylon, "GetPylonVersionString", lambda: "?")()
        return f"pylon {ver}; {names}"

    def serial_():
        from serial.tools import list_ports
        return ", ".join(p.device for p in list_ports.comports()) or "no serial ports"

    for name, fn in (("numpy", numpy_), ("OpenCV", cv2_), ("tifffile", tiff_), ("Qt (PySide6)", qt_),
                     ("serial ports", serial_)):
        check(name, fn)
    if "Qt (PySide6)" in failed:
        print("Cannot test the window without Qt.", flush=True)
        return 1

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QLabel

    _step("create Qt application")
    app = QApplication.instance() or QApplication(sys.argv[:1])
    _ok(f"platform plugin '{app.platformName()}'")

    _step(f"show a test window for {show_window_s:.0f} s")
    lbl = QLabel("WellScan self-test window - Qt works")
    lbl.setMinimumSize(420, 120)
    lbl.setStyleSheet("font-size:16px; padding:20px")
    lbl.show()
    QTimer.singleShot(int(show_window_s * 1000), app.quit)
    app.exec()
    _ok()

    _step("build the WellScan main window")
    from .gui.main_window import MainWindow
    w = MainWindow()
    w._dirty = False
    w.show()
    QTimer.singleShot(int(show_window_s * 1000), app.quit)
    app.exec()
    geo = w.frameGeometry()
    w.close()
    _ok(f"window at {geo.x()},{geo.y()} size {geo.width()}x{geo.height()}")

    # Hardware drivers last: the GUI does not need them to open. Each is loaded in a separate
    # process (when running from source) so a crash inside a driver DLL is reported, not fatal.
    for name, fn, code in (
            ("Zaber Motion Library", zaber_,
             "from zaber_motion.ascii import Connection; from zaber_motion import Library; "
             "Library.check_version(); print('loaded')"),
            ("Basler pylon (pypylon)", pylon_,
             "import sys; from pypylon import pylon; t=pylon.TlFactory.GetInstance().CreateTl('BaslerUsb'); "
             "t is None and sys.exit('pylon USB transport layer not available - install the Basler pylon "
             "Software Suite (USB3 Vision driver)'); d=t.EnumerateDevices(); "
             "print('pylon', pylon.GetPylonVersionString(), ';', "
             "', '.join(x.GetModelName() for x in d) or 'no camera connected')")):
        if "__compiled__" in globals():
            check(name, fn)
            continue
        _step(f"load {name} (separate process)")
        import subprocess
        from .pylondiag import isolate_env
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120,
                           env=isolate_env())
        if r.returncode == 0:
            _ok(r.stdout.strip().splitlines()[-1] if r.stdout.strip() else "")
        else:
            failed.append(name)
            code_hex = f"0x{r.returncode & 0xFFFFFFFF:08X}"
            print(f"   FAILED (exit code {r.returncode} = {code_hex})", flush=True)
            for line in (r.stderr or "").strip().splitlines()[-8:]:
                print("     " + line, flush=True)
            if code_hex == "0xC06D007E":
                print("   -> a DLL this driver needs was not found. Install the Microsoft Visual C++\n"
                      "      2015-2022 Redistributable (x64) and run: pip install --force-reinstall "
                      + ("pypylon" if "pylon" in name else "zaber-motion"), flush=True)

    print("RESULT: " + ("all checks passed - the GUI works on this computer" if not failed
                        else f"FAILED: {', '.join(failed)}"), flush=True)
    return 1 if failed else 0
